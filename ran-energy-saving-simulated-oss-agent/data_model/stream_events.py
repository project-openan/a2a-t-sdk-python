"""The A2A stream-event vocabulary: normalization and the phase-stop predicates.

Both the wire client and the client flows read events in the same shape. Keeping the shape and
the two predicates here means the wire layer never has to import a flow module to decide that a
send phase ended.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final

from a2a.types import StreamResponse, TaskState, TaskStatus
from google.protobuf.json_format import MessageToDict

from data_model.run_constants import TERMINAL_TASK_STATE_NAMES

#: Top-level keys of one ``StreamResponse`` JSON body (``MessageToDict`` camelCase spelling).
#: The real EMS appends wrapper fields such as a top-level ``contextId`` next to ``statusUpdate``;
#: ``ParseDict`` is strict and would reject the whole event, so only these keys reach it.
_STREAM_RESPONSE_FIELDS: Final[tuple[str, ...]] = (
    "task",
    "message",
    "statusUpdate",
    "artifactUpdate",
)


def is_terminal_event(event: Mapping[str, object]) -> bool:
    """Report whether one normalized event is a terminal Task state."""
    return event.get("kind") == "status" and event.get("state") in TERMINAL_TASK_STATE_NAMES


def is_stop_event(event: Mapping[str, object]) -> bool:
    """Report whether one normalized event ends a send phase (message or terminal state)."""
    return event.get("kind") == "message" or is_terminal_event(event)


def stream_response_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Return the ``StreamResponse`` part of one vendor JSON body.

    A body carrying none of the recognized keys is returned unchanged, so a genuinely malformed
    payload still fails to parse instead of silently becoming an empty event.
    """
    selected = {
        key: value for key, value in payload.items() if key in _STREAM_RESPONSE_FIELDS
    }
    return selected or dict(payload)


def stream_response_body(stream_response: StreamResponse) -> dict[str, object]:
    """Return the JSON body of one response frame, keeping every field the peer sent.

    The inspector shows this body as the raw response. It is never truncated or reduced to the
    fields the client flow reads, so an unexpected vendor field stays diagnosable.
    """
    try:
        return MessageToDict(stream_response)
    except Exception:  # noqa: BLE001 - evidence capture must not change the protocol result
        return {}


def _status_message_metadata(status: TaskStatus) -> dict[str, object] | None:
    """Return the status message's metadata map, ``None`` when the message carries none."""
    if not status.HasField("message"):
        return None
    metadata = MessageToDict(status.message.metadata)
    return metadata or None


def _merge_metadata(*maps: dict[str, object] | None) -> dict[str, object] | None:
    """Merge metadata maps, dropping the empty ones; ``None`` when every map is empty."""
    merged: dict[str, object] = {}
    for item in maps:
        if item:
            merged.update(item)
    return merged or None


def _parts_text(parts: Iterable[Any]) -> str:
    """Join every text part of a Message; A2A messages may carry more than one part."""
    return " ".join(part.text for part in parts if part.HasField("text") and part.text)


def normalize_event(stream_response: StreamResponse) -> dict[str, object]:
    """Convert a StreamResponse (status/message/artifact/task) into a flat dict with a 'kind' field."""
    if stream_response.HasField("status_update"):
        update = stream_response.status_update
        status = update.status
        state_name = TaskState.Name(status.state)
        text = ""
        if status.HasField("message") and status.message.parts:
            text = _parts_text(status.message.parts)
        event: dict[str, object] = {
            "kind": "status",
            "task_id": update.task_id,
            "context_id": update.context_id,
            "state": state_name,
            "text": text,
        }
        # The vendor reports one status on both channels: the ``message:send`` reply and a webhook
        # push carry the same status message id. Keep it so the transport can drop the second copy
        # instead of treating a replayed question as a new turn.
        if status.HasField("message") and status.message.message_id:
            event["message_id"] = status.message.message_id
        # The vendor often reuses an older status snapshot. Keep its own timestamp so the client
        # can tell a late replay from a fresh transition instead of trusting arrival order.
        if status.HasField("timestamp") and (status.timestamp.seconds or status.timestamp.nanos):
            event["timestamp"] = (
                datetime.fromtimestamp(
                    status.timestamp.seconds + status.timestamp.nanos / 1e9,
                    UTC,
                )
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
        # A2A carries extension metadata on the event and on its status message. Keep both so a
        # status update can show the Task-T / Negotiation-T payload it actually carried.
        metadata = _merge_metadata(
            MessageToDict(update.metadata) or None,
            _status_message_metadata(status),
        )
        if metadata is not None:
            event["metadata"] = metadata
        return event

    if stream_response.HasField("message"):
        message = stream_response.message
        text = _parts_text(message.parts)
        event: dict[str, object] = {
            "kind": "message",
            "text": text,
            "context_id": message.context_id,
            "message_id": message.message_id,
        }
        if message.task_id:
            # A message that continues a Task is an observation of that Task, not a free-standing
            # vendor question; dropping the id made the pump relay progress text as a question.
            event["task_id"] = message.task_id
        metadata = MessageToDict(message.metadata)
        if metadata:
            event["metadata"] = metadata
        return event

    if stream_response.HasField("artifact_update"):
        update = stream_response.artifact_update
        artifact = update.artifact
        event: dict[str, object] = {
            "kind": "artifact",
            "task_id": update.task_id,
            "artifact_id": artifact.artifact_id,
            "name": artifact.name,
        }
        if artifact.parts:
            texts = [part.text for part in artifact.parts if part.HasField("text") and part.text]
            if texts:
                event["text"] = " ".join(texts)
            data_part = next(
                (part for part in artifact.parts if part.HasField("data")), None
            )
            if data_part is not None:
                event["data"] = MessageToDict(data_part.data)
        metadata = _merge_metadata(
            MessageToDict(update.metadata) or None,
            MessageToDict(artifact.metadata) if artifact.HasField("metadata") else None,
        )
        if metadata is not None:
            event["metadata"] = metadata
        return event

    if stream_response.HasField("task"):
        task = stream_response.task
        state_name = ""
        text = ""
        message_metadata: dict[str, object] | None = None
        if task.HasField("status"):
            state_name = TaskState.Name(task.status.state)
            if task.status.HasField("message") and task.status.message.parts:
                text = _parts_text(task.status.message.parts)
            message_metadata = _status_message_metadata(task.status)
        event: dict[str, object] = {
            "kind": "status",
            "task_id": task.id,
            "context_id": task.context_id,
            "state": state_name,
        }
        if text:
            event["text"] = text
        if task.HasField("status") and task.status.HasField("message") and task.status.message.message_id:
            # The synchronous reply is a ``task`` document; the webhook twin is a ``statusUpdate``.
            # The same status message id on both is what lets the transport keep only one turn.
            event["message_id"] = task.status.message.message_id
        if message_metadata is not None:
            event["metadata"] = message_metadata
        # The Task envelope is itself the creation payload: its history carries the original user
        # message, including the Task-T that created the task. Keep it so the wire view can show
        # the accepted creation parameters instead of only the state name.
        task_payload = MessageToDict(task)
        if task_payload:
            event["task"] = task_payload
        return event

    raise ValueError("Unsupported StreamResponse: no recognized event field set")
