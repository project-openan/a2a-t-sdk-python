"""Test-only AgentCard builder for the client-runtime tests."""

from __future__ import annotations

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentSkill,
    SecurityRequirement,
    SecurityScheme,
    HTTPAuthSecurityScheme,
    StringList,
)
from a2a.utils.constants import TransportProtocol
from a2a_t.core.metadata import NEGOTIATION_T_EXTENSION_URI, TASK_T_EXTENSION_URI


def build_agent_card(*, host: str, port: int, secured: bool = False) -> AgentCard:
    """Build a peer AgentCard declaring the Task-T and Negotiation-T extensions.

    Args:
        host: advertised bind host.
        port: advertised bind port.
        secured: declare HTTP bearer authentication so a client discovers the requirement.
    """
    card = AgentCard(
        name="RAN EMS Agent",
        description="Test peer of the RAN energy-saving client.",
        version="1.0.0",
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=True,
            extensions=[
                AgentExtension(
                    uri=TASK_T_EXTENSION_URI,
                    description="Extension of structured prompt TASK-T requests.",
                    required=False,
                ),
                AgentExtension(
                    uri=NEGOTIATION_T_EXTENSION_URI,
                    description="Extension of structured prompt Negotiation-T requests.",
                    required=False,
                ),
            ],
        ),
        default_input_modes=["application/json", "text/plain"],
        default_output_modes=["application/json", "text/plain"],
        skills=[
            AgentSkill(
                id="energy-saving",
                name="RAN energy saving",
                description="Test peer skill.",
                tags=["energy saving"],
            )
        ],
        security_schemes=(
            {"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="bearer"))}
            if secured
            else {}
        ),
        security_requirements=([SecurityRequirement(schemes={"bearer": StringList()})] if secured else []),
    )
    card.supported_interfaces.add(
        url=f"http://{host}:{port}",
        protocol_binding=TransportProtocol.HTTP_JSON.value,
        protocol_version="1.0.0",
    )
    return card
