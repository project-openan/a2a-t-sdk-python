"""HTTP semantics of the mock RAN agent that differ from a plain A2A SDK server.

The vendor EMS keeps one immutable push-notification config per Task and rejects a follow-up on a
terminal Task. These tests pin the mock to the same contract so a client that passes here does not
fail on the real machine.
"""

from __future__ import annotations

import httpx
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue_v2 import EventQueue
from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
from a2a.types import Task, TaskState, TaskStatus

from starlette.applications import Starlette

from tests.integration_helpers import running_http_app
from testing.mock_ran_agent.server_app import build_agent_card, build_rest_app

#: REST calls need the protocol version the server routes declare.
_PROTOCOL_HEADERS = {"A2A-Version": "1.0", "Content-Type": "application/json"}


class _UnusedExecutor(AgentExecutor):
    """Executor that must never run: every request below is rejected before execution."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise AssertionError("the request should have been rejected before execution")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise AssertionError("the request should have been rejected before execution")


def _app_with_store() -> tuple[Starlette, InMemoryTaskStore]:
    """Build one REST app and return it with the Task store shared by the tests."""
    task_store = InMemoryTaskStore()
    app = build_rest_app(
        agent_card=build_agent_card(host="127.0.0.1", port=8000),
        executor=_UnusedExecutor(),  # type: ignore[arg-type]
        task_store=task_store,
    )
    return app, task_store


async def _save_task(store: InMemoryTaskStore, state: TaskState) -> None:
    """Persist one Task in the requested state."""
    task = Task(
        id="task-1",
        context_id="ctx-1",
        status=TaskStatus(state=state),
    )
    await store.save(task, ServerCallContext())


async def test_push_config_is_single_and_immutable() -> None:
    """A second registration answers 500 and does not add or replace a config."""
    app, store = _app_with_store()
    await _save_task(store, TaskState.TASK_STATE_WORKING)

    with running_http_app(app) as base_url:
        async with httpx.AsyncClient() as client:
            first = await client.post(
                f"{base_url}/tasks/task-1/pushNotificationConfigs",
                json={"id": "cfg-1", "url": "http://127.0.0.1:9000/webhook"},
                headers=_PROTOCOL_HEADERS,
            )
            assert first.status_code == 200

            second = await client.post(
                f"{base_url}/tasks/task-1/pushNotificationConfigs",
                json={"id": "cfg-2", "url": "http://127.0.0.1:9001/other"},
                headers=_PROTOCOL_HEADERS,
            )
            assert second.status_code == 500
            assert second.json()["error"]["message"] == "Config already exist"

            resend = await client.post(
                f"{base_url}/tasks/task-1/pushNotificationConfigs",
                json={"id": "cfg-1", "url": "http://127.0.0.1:9000/webhook"},
                headers=_PROTOCOL_HEADERS,
            )
            assert resend.status_code == 500

            listing = await client.get(
                f"{base_url}/tasks/task-1/pushNotificationConfigs",
                headers=_PROTOCOL_HEADERS,
            )
            assert listing.status_code == 200
            configs = listing.json()["configs"]
            assert [config["id"] for config in configs] == ["cfg-1"]
            assert configs[0]["url"] == "http://127.0.0.1:9000/webhook"


async def test_deleting_an_unknown_push_config_is_a_silent_success() -> None:
    """The vendor answers 200 even when the named config id does not exist."""
    app, store = _app_with_store()
    await _save_task(store, TaskState.TASK_STATE_WORKING)

    with running_http_app(app) as base_url:
        async with httpx.AsyncClient() as client:
            response = await client.delete(
                f"{base_url}/tasks/task-1/pushNotificationConfigs/missing",
                headers=_PROTOCOL_HEADERS,
            )

    assert response.status_code == 200


async def test_a_follow_up_on_a_terminal_task_is_rejected() -> None:
    """A CANCELED Task cannot accept another message: 400 UNSUPPORTED_OPERATION."""
    app, store = _app_with_store()
    await _save_task(store, TaskState.TASK_STATE_CANCELED)

    body = {
        "message": {
            "messageId": "msg-1",
            "role": "ROLE_USER",
            "taskId": "task-1",
            "contextId": "ctx-1",
            "parts": [{"text": "modify the plan"}],
        }
    }
    with running_http_app(app) as base_url:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{base_url}/message:send",
                json=body,
                headers=_PROTOCOL_HEADERS,
            )

    assert response.status_code == 400
    error = response.json()["error"]
    assert "terminal state" in error["message"]
    assert any(detail.get("reason") == "UNSUPPORTED_OPERATION" for detail in error["details"])
