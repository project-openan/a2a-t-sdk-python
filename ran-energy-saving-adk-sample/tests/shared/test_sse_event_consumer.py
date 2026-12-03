"""Normalized A2A events keep the extension payloads the presentation renders.

The wire inspector must be able to show the structured Task-T that created a task and the
Negotiation-T / Task-T metadata of later status and artifact updates. The normalizer is the only
place where the protobuf payload is still available, so these tests pin that it does not drop it.
"""

from __future__ import annotations

from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.types import (
    Artifact,
    Message,
    Role,
    StreamResponse,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a_t.core.metadata import TASK_T_EXTENSION_URI, TEMPLATE_URI_METADATA_KEY
from shared.sse_event_consumer import normalize_event

TASK_T_TEXT = "## Operation Type\n\nCreate\n\n## Task Object\n\nThe area is Region A."


def _user_message() -> Message:
    message = Message(role=Role.ROLE_USER, message_id="message-1", context_id="context-1")
    message.parts.add(text="create ran energy saving task")
    message.metadata[TASK_T_EXTENSION_URI] = TASK_T_TEXT
    message.metadata[TEMPLATE_URI_METADATA_KEY] = "urn:task-t-template"
    return message


def test_task_creation_event_keeps_the_task_history_with_its_task_t_metadata() -> None:
    task = new_task_from_user_message(_user_message())
    task.id = "task-1"

    event = normalize_event(StreamResponse(task=task))

    assert event["kind"] == "status"
    assert event["state"] == "TASK_STATE_SUBMITTED"
    task_payload = event["task"]
    assert isinstance(task_payload, dict)
    assert task_payload["id"] == "task-1"
    history = task_payload["history"]
    assert isinstance(history, list) and len(history) == 1
    assert history[0]["metadata"][TASK_T_EXTENSION_URI] == TASK_T_TEXT


def test_status_update_keeps_the_event_metadata_and_the_status_message() -> None:
    message = Message(role=Role.ROLE_AGENT, message_id="message-2")
    message.parts.add(text="Region: Region A; Progress: the report is ready.")

    status = TaskStatus(state=TaskState.TASK_STATE_WORKING)
    status.message.CopyFrom(message)
    response = StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id="task-1",
            context_id="context-1",
            status=status,
            metadata={
                TASK_T_EXTENSION_URI: "1. Basic information\n- Region: Region A",
                TEMPLATE_URI_METADATA_KEY: "urn:task-t-template",
            },
        )
    )

    event = normalize_event(response)

    assert event["kind"] == "status"
    assert event["text"] == "Region: Region A; Progress: the report is ready."
    metadata = event["metadata"]
    assert isinstance(metadata, dict)
    assert metadata[TASK_T_EXTENSION_URI] == "1. Basic information\n- Region: Region A"


def test_artifact_update_keeps_the_event_metadata() -> None:
    artifact = Artifact(artifact_id="artifact-1", name="energy saving intent report")
    artifact.parts.add(text="report")
    response = StreamResponse(
        artifact_update=TaskArtifactUpdateEvent(
            task_id="task-1",
            context_id="context-1",
            artifact=artifact,
            metadata={TASK_T_EXTENSION_URI: "report metadata"},
        )
    )

    event = normalize_event(response)

    assert event["kind"] == "artifact"
    metadata = event["metadata"]
    assert isinstance(metadata, dict)
    assert metadata[TASK_T_EXTENSION_URI] == "report metadata"


def test_a_status_update_keeps_the_peer_message_id() -> None:
    """The NMS reports one status on both channels; the id is what proves the copies are one."""
    message = Message(role=Role.ROLE_AGENT, message_id="message-2")
    message.parts.add(text="Not feasible, please confirm")
    status = TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED)
    status.message.CopyFrom(message)
    response = StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id="task-1",
            context_id="context-1",
            status=status,
        )
    )

    event = normalize_event(response)

    assert event["message_id"] == "message-2"


def test_a_task_envelope_keeps_the_peer_status_message_id() -> None:
    """The synchronous reply is a ``task`` document; its status message is the same one pushed."""
    task = new_task_from_user_message(_user_message())
    task.id = "task-1"
    task.status.state = TaskState.TASK_STATE_INPUT_REQUIRED
    message = Message(role=Role.ROLE_AGENT, message_id="message-3")
    message.parts.add(text="Not feasible, please confirm")
    task.status.message.CopyFrom(message)

    event = normalize_event(StreamResponse(task=task))

    assert event["message_id"] == "message-3"


def test_a_status_update_keeps_the_peer_timestamp() -> None:
    """The peer's status time must survive so a replayed snapshot is distinguishable."""
    from google.protobuf.timestamp_pb2 import Timestamp

    status = TaskStatus(state=TaskState.TASK_STATE_WORKING)
    status.timestamp.CopyFrom(Timestamp(seconds=1_760_000_000, nanos=500_000_000))
    response = StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id="task-1",
            context_id="context-1",
            status=status,
        )
    )

    event = normalize_event(response)

    assert event["timestamp"] == "2025-10-09T08:53:20.500Z"


def test_a_multi_part_status_message_is_joined_not_truncated() -> None:
    """A2A messages carry a list of parts; only reading part zero drops the rest."""
    message = Message(role=Role.ROLE_AGENT, message_id="message-3")
    message.parts.add(text="Region: Region A.")
    message.parts.add(text="Rate: 10 Mbps.")
    status = TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED)
    status.message.CopyFrom(message)
    response = StreamResponse(
        status_update=TaskStatusUpdateEvent(
            task_id="task-1",
            context_id="context-1",
            status=status,
        )
    )

    event = normalize_event(response)

    assert event["text"] == "Region: Region A. Rate: 10 Mbps."


def test_a_multi_part_agent_message_is_joined_not_truncated() -> None:
    message = Message(role=Role.ROLE_AGENT, message_id="message-4")
    message.parts.add(text="First fact.")
    message.parts.add(text="Second fact.")

    event = normalize_event(StreamResponse(message=message))

    assert event["text"] == "First fact. Second fact."


def test_a_multi_part_artifact_report_is_joined() -> None:
    artifact = Artifact(artifact_id="artifact-2", name="energy saving intent report")
    artifact.parts.add(text="report part one")
    artifact.parts.add(text="report part two")
    response = StreamResponse(
        artifact_update=TaskArtifactUpdateEvent(task_id="task-1", artifact=artifact)
    )

    event = normalize_event(response)

    assert event["text"] == "report part one report part two"


def test_a_multi_part_task_status_is_joined() -> None:
    message = Message(role=Role.ROLE_AGENT, message_id="message-5")
    message.parts.add(text="Region: Region A.")
    message.parts.add(text="Report: ready.")
    status = TaskStatus(state=TaskState.TASK_STATE_INPUT_REQUIRED)
    status.message.CopyFrom(message)
    response = StreamResponse(
        task=Task(id="task-1", context_id="context-1", status=status)
    )

    event = normalize_event(response)

    assert event["text"] == "Region: Region A. Report: ready."
