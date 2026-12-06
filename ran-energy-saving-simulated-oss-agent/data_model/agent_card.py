"""AgentCard identity constants of the RAN energy-saving sample.

The constants live in ``shared`` so the client can name the peer it expects without importing a
server assembly.
"""

from __future__ import annotations

from typing import Final

#: AgentCard name of the RAN peer.
AGENT_CARD_NAME: Final[str] = "RAN EMS Agent"

#: Provider organization of the RAN peer.
AGENT_CARD_ORGANIZATION: Final[str] = "Huawei"
