"""Push-notification config store mirroring the vendor EMS's single, immutable config.

The vendor keeps at most one push configuration per Task. Registering a second one — a new id, the
same id with a new URL, or a re-send of the same config — answers HTTP 500 ``Config already exist``
and leaves the stored config untouched. The SDK's in-memory store is an upsert that appends a new
id and replaces a matching one, so the mock wraps it instead of using it directly.
"""

from __future__ import annotations

import asyncio

from a2a.server.context import ServerCallContext
from a2a.server.tasks.inmemory_push_notification_config_store import (
    InMemoryPushNotificationConfigStore,
)
from a2a.server.tasks.push_notification_config_store import PushNotificationConfigStore
from a2a.types import TaskPushNotificationConfig
from a2a.utils.errors import InternalError


class SinglePushNotificationConfigStore(PushNotificationConfigStore):
    """Store accepting one config per Task and rejecting every later registration.

    Reads and deletes delegate to the SDK's in-memory store; the vendor's ``DELETE`` of a missing
    config id stays a silent success and is therefore not special-cased here.
    """

    def __init__(self) -> None:
        """Create the store with its in-memory backing store."""
        self._inner = InMemoryPushNotificationConfigStore()
        self._lock = asyncio.Lock()

    async def set_info(
        self,
        task_id: str,
        notification_config: TaskPushNotificationConfig,
        context: ServerCallContext,
    ) -> TaskPushNotificationConfig:
        """Store the first config of a Task; reject every later one with the vendor's 500.

        The check spans every owner (``get_info_for_dispatch``): the vendor has one config per Task,
        not one per caller.
        """
        async with self._lock:
            if await self._inner.get_info_for_dispatch(task_id):
                raise InternalError(message="Config already exist")
            stored = await self._inner.set_info(task_id, notification_config, context)
        if stored is None:
            raise InternalError(message="Push config store returned no config")
        return stored

    async def get_info(
        self,
        task_id: str,
        context: ServerCallContext,
    ) -> list[TaskPushNotificationConfig]:
        """Return the caller's configs of one Task."""
        return await self._inner.get_info(task_id, context)

    async def get_info_for_dispatch(
        self,
        task_id: str,
    ) -> list[TaskPushNotificationConfig]:
        """Return every config of one Task (the push dispatch path)."""
        return await self._inner.get_info_for_dispatch(task_id)

    async def delete_info(
        self,
        task_id: str,
        context: ServerCallContext,
        config_id: str | None = None,
    ) -> None:
        """Delete one config id, or every config of the Task when no id is given."""
        await self._inner.delete_info(task_id, context, config_id)
