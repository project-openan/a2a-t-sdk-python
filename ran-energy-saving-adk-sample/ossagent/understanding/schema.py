"""Structured business intent produced by the request understanding step.

The schema mirrors :class:`ossagent.understanding.intent.ProcessedIntent`. The request reader asks
ADK for a response conforming to :class:`BusinessIntent`; the processor validates the final text
against this schema, so the client never reads business fields out of arbitrary prose.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator


class BusinessIntent(BaseModel):
    """Business reading of one operator request.

    Attributes:
        operation_type: ``Create`` or ``Modify``; ambiguous requests are ``Create``.
        region: Target region, kept verbatim even when the request names an unknown one.
        sites: Site names the request names, in order.
        windows: Guaranteed-throughput windows in the notation the request used.
        energy_saving_goal: Goal stated by the request; empty when it states none.
        task_description: What the request asks the task to do.
        expected_output: Expected output stated by the request.
        background_event: Optional context such as a planned outage, kept verbatim.
        missing_fields: Business fields the request does not provide; never invented.
        conflicts: Conflicts the request contains; never repaired.
    """

    operation_type: Literal["Create", "Modify"] = "Create"
    region: str = ""
    sites: list[str] = Field(default_factory=list)
    windows: list[str] = Field(default_factory=list)
    energy_saving_goal: str = ""
    task_description: str = ""
    expected_output: str = ""
    background_event: str | None = None
    missing_fields: list[str] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_a_reading(self) -> BusinessIntent:
        """Reject an object that carries no business field at all.

        Every field has a default so a partial reading stays valid, which also lets ``{}``
        validate as a confident "Create" of nothing. That is not a reading: let the caller fall
        back to the operator's raw text instead.
        """
        readings = (
            self.region,
            *self.sites,
            *self.windows,
            self.energy_saving_goal,
            self.task_description,
            self.expected_output,
            self.background_event or "",
            *self.missing_fields,
            *self.conflicts,
        )
        if not any(value.strip() for value in readings):
            raise ValueError("the intent carries no business field")
        return self
