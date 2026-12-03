"""Request understanding step of the RAN energy-saving sample.

The client pipeline calls this step once per run to read the operator's request into the business
fields shown in the intent panel and used by approval 1. It is not an ADK entry point: no
``root_agent`` is exported, so ``adk run`` / ``adk web`` cannot load it as a standalone agent.

The model comes from :func:`shared.model_factory.build_adk_model`, so the step uses the configured
OpenAI-compatible endpoint. ``output_schema`` asks ADK to request a JSON response conforming to
:class:`BusinessIntent`; the processor parses and validates the final text, because an
OpenAI-compatible gateway may ignore ``response_format``.
"""

from __future__ import annotations

from pathlib import Path

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from shared.model_factory import build_adk_model

from ossagent.understanding.schema import BusinessIntent

#: Name of the request-understanding model call.
REQUEST_UNDERSTANDING_NAME = "ran_energy_request_understanding"

#: Location of the request-reading instruction.
INSTRUCTION_PATH = Path(__file__).resolve().parent / "prompts" / "request_reading.md"

#: Instruction served to the model.
REQUEST_READING_INSTRUCTION = INSTRUCTION_PATH.read_text(encoding="utf-8")


def build_request_reader(model: BaseLlm | None = None) -> LlmAgent:
    """Build the model call that reads one operator request into business fields.

    Args:
        model: Model to use; defaults to :func:`shared.model_factory.build_adk_model`.
    """
    return LlmAgent(
        name=REQUEST_UNDERSTANDING_NAME,
        model=model if model is not None else build_adk_model(),
        description="Reads one operator request into the RAN energy-saving business fields.",
        instruction=REQUEST_READING_INSTRUCTION,
        output_schema=BusinessIntent,
    )
