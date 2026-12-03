"""Discovery URL helpers of the client runtime."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Final

from shared.config import (
    SampleConfig,
)

from ossagent.runtime.assembly.sdk_env import _env_values

#: Discovery key of the direct server base URL.
DIRECT_SERVER_URL_ENV_KEY: Final[str] = "A2AT_SAMPLE_DIRECT_SERVER_URL"

_LOGGER = logging.getLogger("ran_energy_saving.client_runtime")

def _direct_base_url(config: SampleConfig, env_path: Path | None) -> str:
    """Return the direct-discovery server URL (configured value or the sample bind address)."""
    configured = _env_values(env_path).get(DIRECT_SERVER_URL_ENV_KEY, "").strip()
    return configured or f"http://{config.host}:{config.port}"


def _peer_streams(agent_card: object) -> bool:
    """Return whether one peer AgentCard advertises streaming."""
    capabilities = getattr(agent_card, "capabilities", None)
    return bool(getattr(capabilities, "streaming", False))


def _server_auth_headers(config: SampleConfig) -> dict[str, str]:
    """Return the bearer header of the client-to-server A2A calls, empty when open."""
    token = config.server_auth_token.strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


