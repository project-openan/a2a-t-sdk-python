"""Negotiation decision model of the OSS Agent.

The client runtime calls this model once per inbound proposal and turns its ``NegotiationDecision``
into protocol content. It is an internal component of the OSS Agent, not a standalone ADK entry
point: no ``root_agent`` is exported, so ``adk run`` / ``adk web`` cannot load it as an agent.

The model comes from :func:`infra.model_factory.build_adk_model`, so it uses the configured
OpenAI-compatible endpoint. ``output_schema`` asks ADK to request a JSON response conforming to
:class:`data_model.models.NegotiationDecision`; the provider parses and validates the final text,
because an OpenAI-compatible gateway may ignore ``response_format``.

The model deliberately has no network inventory: the server is the authority for region, site and
cell names, so a client-side ``unknown_cell`` would be a judgment the client must not make.
"""

from __future__ import annotations

from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from infra.model_factory import build_adk_model
from data_model.models import NegotiationDecision

#: Name of the negotiation decision model call.
DECISION_MODEL_NAME = "ran_energy_negotiation_decision"

#: Location of the decision instruction.
INSTRUCTION_PATH = Path(__file__).resolve().parent / "prompts" / "negotiation_decision.md"

#: Instruction served to the model.
DECISION_INSTRUCTION = INSTRUCTION_PATH.read_text(encoding="utf-8")


def build_decision_model(model: BaseLlm | None = None) -> LlmAgent:
    """Build the model call that produces one negotiation decision.

    Args:
        model: Model to use; defaults to :func:`infra.model_factory.build_adk_model`.
    """
    return LlmAgent(
        name=DECISION_MODEL_NAME,
        model=model if model is not None else build_adk_model(),
        description=(
            "Decides how the client answers a RAN energy-saving negotiation proposal: accept "
            "(with the corrected target in the accept content), reject, or abort."
        ),
        instruction=DECISION_INSTRUCTION,
        output_schema=NegotiationDecision,
    )
