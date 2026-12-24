# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""End-to-end wire contract of the negotiation context (issue #129).

One negotiation exchange through the real a2a-sdk REST transport, in process (httpx
ASGITransport -> Starlette -> DefaultRequestHandler): the client sends an ACCEPT built by
``MetadataContent.build_metadata_content``, the server answers with a PROPOSE built the same way.
On both receiving sides the numbers arrive as doubles and ``NegotiationContext.from_metadata``
gives back the integers that were sent.

Requires a2a-sdk integration deps (marker ``a2a``; opt-in via A2AT_TEST_A2A=1).
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    MetadataContent,
    NegotiationContext,
    NegotiationPerformative,
)
from a2a_t.core.standard_templates import (
    INFORMATION_NEGOTIATION_ACCEPT_REJECT_URI,
    INFORMATION_NEGOTIATION_PROPOSE_URI,
)

pytestmark = [
    pytest.mark.a2a,
    pytest.mark.skipif(not os.environ.get("A2AT_TEST_A2A"), reason="set A2AT_TEST_A2A=1 (requires integration deps)"),
]

SESSION_ID = "7562d7d4-10a5-49e6-ab53-8c7a06acf9b8"
CLIENT_CONTEXT = NegotiationContext(SESSION_ID, 1, 5, NegotiationPerformative.ACCEPT)
SERVER_CONTEXT = NegotiationContext(SESSION_ID, 2, 5, NegotiationPerformative.PROPOSE)


def _metadata(template_uri: str, context: NegotiationContext) -> dict[str, object]:
    return MetadataContent(template_uri, "negotiation text", NEGOTIATION_T_EXTENSION_URI, context).build_metadata_content()


def _build_app(received: list[dict[str, Any]]) -> tuple[Any, Any]:
    from a2a.server.agent_execution import AgentExecutor
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.routes import create_agent_card_routes, create_rest_routes
    from a2a.server.tasks.inmemory_task_store import InMemoryTaskStore
    from a2a.types.a2a_pb2 import AgentCard, AgentInterface, Message, Role
    from google.protobuf.json_format import MessageToDict
    from starlette.applications import Starlette

    class NegotiationExecutor(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None:
            received.append(MessageToDict(context.message).get("metadata") or {})
            reply = Message(message_id="m-propose", role=Role.ROLE_AGENT, context_id=context.context_id or "")
            reply.parts.add().text = "propose"
            reply.metadata.update(_metadata(INFORMATION_NEGOTIATION_PROPOSE_URI, SERVER_CONTEXT))
            await event_queue.enqueue_event(reply)

        async def cancel(self, context: Any, event_queue: Any) -> None: ...

    card = AgentCard(
        name="negotiation-wire",
        description="negotiation wire contract server",
        version="1.0",
        supported_interfaces=[
            AgentInterface(protocol_binding="HTTP+JSON", protocol_version="1.0", url="http://testserver")
        ],
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
    )
    card.capabilities.streaming = True
    handler = DefaultRequestHandler(
        agent_executor=NegotiationExecutor(), task_store=InMemoryTaskStore(), agent_card=card
    )
    app = Starlette(routes=[*create_agent_card_routes(card), *create_rest_routes(handler)])
    return app, card


async def test_negotiation_context_round_trips_through_the_a2a_transport() -> None:
    import httpx
    from a2a.client.client import ClientCallContext, ClientConfig
    from a2a.client.client_factory import ClientFactory
    from a2a.types.a2a_pb2 import Role, SendMessageRequest
    from a2a.utils.constants import TransportProtocol
    from google.protobuf.json_format import MessageToDict

    server_received: list[dict[str, Any]] = []
    app, card = _build_app(server_received)
    httpx_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")
    client = ClientFactory(
        ClientConfig(
            httpx_client=httpx_client,
            supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
            use_client_preference=True,
            streaming=True,
        )
    ).create(card)

    request = SendMessageRequest()
    request.message.message_id = "m-accept"
    request.message.role = Role.ROLE_USER
    request.message.context_id = "C-wire"
    request.message.parts.add().text = "accept"
    request.message.metadata.update(_metadata(INFORMATION_NEGOTIATION_ACCEPT_REJECT_URI, CLIENT_CONTEXT))
    call_context = ClientCallContext(service_parameters={"A2A-Extensions": NEGOTIATION_T_EXTENSION_URI})
    try:
        events = [event async for event in client.send_message(request, context=call_context)]
    finally:
        await httpx_client.aclose()

    # Server side: the client's ACCEPT.
    assert len(server_received) == 1
    server_wire = server_received[0][NEGOTIATION_CONTEXT_METADATA_KEY]
    assert type(server_wire["round"]) is float and type(server_wire["maxRounds"]) is float
    assert NegotiationContext.from_metadata(server_received[0]) == CLIENT_CONTEXT

    # Client side: the server's PROPOSE.
    replies = [event.message for event in events if event.HasField("message")]
    assert len(replies) == 1
    client_metadata = MessageToDict(replies[0]).get("metadata") or {}
    client_wire = client_metadata[NEGOTIATION_CONTEXT_METADATA_KEY]
    assert type(client_wire["round"]) is float and type(client_wire["maxRounds"]) is float
    parsed = NegotiationContext.from_metadata(client_metadata)
    assert parsed == SERVER_CONTEXT
    assert type(parsed.round) is int and type(parsed.max_rounds) is int
