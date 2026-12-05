"""Polling-only runtime used after a UI restart."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from a2a.client import ClientConfig, create_client
from a2a.utils.constants import TransportProtocol
from data_model.agent_card import AGENT_CARD_NAME, AGENT_CARD_ORGANIZATION
from infra.config import (
    DISCOVERY_EMS,
    SampleConfig,
)
from infra.tracing.propagation import inject_outgoing

from ossagent.composition.wiring.discovery import _direct_base_url, _server_auth_headers
from ossagent.a2a.a2at_client.flow.client_flow import (
    ClientFlowResult,
)
from ossagent.a2a.a2a_client.discovery import discover_agent
from ossagent.a2a.a2a_client.client import (
    EmsClient,
    EmsConfig,
)


@dataclass
class PollRuntime:
    """Minimal runtime that only polls an already-created remote Task.

    A UI restart rehydrates a run from SQLite; replaying the client flow would send a second
    request. This runtime exposes the same ``a2a_client`` / ``ems_client`` surface that
    :meth:`RunManager._poll_remote_task` reads, and nothing else.
    """

    a2a_client: Any | None = None
    ems_client: EmsClient | None = None
    httpx_client: httpx.AsyncClient | None = None
    manual_provider: Any | None = None

    async def run(self, **kwargs: object) -> ClientFlowResult:
        """Refuse to replay a recovered run."""
        del kwargs
        raise RuntimeError("A recovered run can only poll its existing remote Task.")

    async def aclose(self) -> None:
        """Close the polling HTTP client."""
        if self.httpx_client is not None:
            await self.httpx_client.aclose()


async def build_poll_runtime(
    config: SampleConfig,
    *,
    discovery: str,
    env_path: Path | None = None,
) -> PollRuntime:
    """Build the client used to poll a remote Task after a UI restart."""
    if discovery == DISCOVERY_EMS:
        return PollRuntime(ems_client=EmsClient(EmsConfig.from_config(config)))
    discovered = await discover_agent(
        discovery=discovery,
        organization=AGENT_CARD_ORGANIZATION,
        name=AGENT_CARD_NAME,
        direct_base_url=_direct_base_url(config, env_path),
        ems_a2a_base=config.ems_a2a_base,
        env_path=env_path,
    )
    httpx_client = httpx.AsyncClient(
        timeout=config.http_timeout_seconds,
        trust_env=False,
        headers=_server_auth_headers(config),
        event_hooks={"request": [inject_outgoing]},
    )
    try:
        a2a_client = await create_client(
            discovered.agent_card,
            client_config=ClientConfig(
                streaming=False,
                httpx_client=httpx_client,
                supported_protocol_bindings=[TransportProtocol.HTTP_JSON],
                use_client_preference=True,
            ),
        )
    except Exception:
        await httpx_client.aclose()
        raise
    return PollRuntime(a2a_client=a2a_client, httpx_client=httpx_client)
