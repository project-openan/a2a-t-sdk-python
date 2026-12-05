"""Projection of a finished flow into its result payload."""

from __future__ import annotations

from collections.abc import Mapping

from data_model.run_constants import FINAL_STATE_TASK_COMPLETED

from ossagent.a2a.a2at_client.flow.models import ClientFlowResult
from ossagent.a2a.a2at_client.protocol.text import string_field


def fill_result(result: ClientFlowResult, context_id: str | None) -> None:
    """Fill the context id, task id and report payload of one result.

    The ADK executor emits one artifact per tool call and a final artifact named after the report;
    the report artifact wins, the first artifact is only the fallback so a Task that produced no
    named report still exposes something useful.
    """
    result.context_id = result.context_id or context_id
    report_events: list[dict[str, object]] = []
    fallback_event: dict[str, object] | None = None
    for event in result.events:
        task_id = string_field(event, "task_id")
        if task_id:
            result.task_id = task_id
        if event.get("kind") == "artifact":
            fallback_event = fallback_event or event
            if "report" in (string_field(event, "name") or "").lower():
                report_events.append(event)
    # A rejected change still carries tool artifacts (the profile and the evaluation), but it has
    # no report. Never expose the first tool result as if it were the energy-saving report.
    if result.final_state != FINAL_STATE_TASK_COMPLETED:
        return
    selected = report_events or ([fallback_event] if fallback_event is not None else [])
    for event in selected:
        data = event.get("data")
        if isinstance(data, Mapping):
            result.reports.append(dict(data))
        else:
            result.reports.append(
                {key: value for key, value in event.items() if key in ("text", "name", "artifact_id")}
            )
    if result.reports:
        # A two-phase run has a baseline report and the modified report; the latter is the result.
        result.report = result.reports[-1]


__all__ = ["fill_result"]
