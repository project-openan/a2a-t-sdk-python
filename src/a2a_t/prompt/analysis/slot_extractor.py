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

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from a2a_t.common.prompt_resources.models import SlotSchema
from a2a_t.prompt.common.models import PromptReference
from a2a_t.prompt.validation.models import SlotValidationError

from .errors import SlotExtractionError
from .json_schema_builder import AnalysisJsonSchemaBuilder
from .message_builder import AnalysisMessageBuilder
from .models import SlotExtractionResult

_LOGGER = logging.getLogger(__name__)

#: Slot-extraction error codes accepted from the model response. The prompt contract teaches the
#: catalog pair (``slot.not_provided`` / ``slot.constraint_violated`` with ``facts`` and no
#: message, Java parity); the legacy pair is kept for backward compatibility and mapped at the
#: orchestrator boundary.
SUPPORTED_SLOT_ERROR_CODES: frozenset[str] = frozenset(
    {
        "slot.not_provided",
        "slot.constraint_violated",
        "slot.intent_unclear",
        "missing_input",
        "invalid_value",
    }
)

#: Compact error-code aliases accepted in the LLM-facing array contract.
COMPACT_SLOT_ERROR_CODES: dict[str, str] = {
    "np": "slot.not_provided",
    "cv": "slot.constraint_violated",
    "iu": "slot.intent_unclear",
}


#: Default reasoning effort of the slot extraction call: hidden reasoning tokens would dwarf
#: the compact slot output, so extraction runs with reasoning disabled unless overridden.
DEFAULT_SLOT_EXTRACTION_REASONING_EFFORT: str = "none"


class SlotExtractor:
    """Extract slot values from normalized input with an LLM-backed structured call."""

    def __init__(
        self,
        *,
        llm_client: Any,
        message_builder: AnalysisMessageBuilder | None = None,
        json_schema_builder: AnalysisJsonSchemaBuilder | None = None,
        reasoning_effort: str | None = DEFAULT_SLOT_EXTRACTION_REASONING_EFFORT,
    ) -> None:
        self._llm_client = llm_client
        self._message_builder = message_builder or AnalysisMessageBuilder()
        self._json_schema_builder = json_schema_builder or AnalysisJsonSchemaBuilder()
        self._reasoning_effort = reasoning_effort
        self.last_raw_response_content: str | None = None

    def extract(
        self,
        *,
        normalized_input: str,
        reference: PromptReference,
        template_text: str,
        slot_schema: SlotSchema,
        system_prompt: str,
        user_prompt: str,
        data_schema: Mapping[str, object] | None = None,
    ) -> SlotExtractionResult:
        """Run slot extraction and normalize the structured LLM response.

        The optional ``data_schema`` describes the meaning of each structured input field and is
        appended to the extraction user message (Java ``extractSlots(input, code, language,
        dataSchema)`` — the schema-guided variant of the metadata-content generation APIs).
        """
        llm_slot_schema = SlotSchema(
            scenario_code=slot_schema.scenario_code,
            slots=[slot for slot in slot_schema.slots if slot.derived is None],
        )
        messages = self._message_builder.build_slot_extraction_messages(
            normalized_input=normalized_input,
            reference=reference,
            slot_schema=llm_slot_schema,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            template_text=template_text,
            data_schema=data_schema,
        )
        response = self._llm_client.structured(
            messages=messages,
            json_schema=self._json_schema_builder.build_slot_extraction_schema(slot_schema=llm_slot_schema),
            reasoning_effort=self._reasoning_effort,
        )
        self.last_raw_response_content = response.content
        return self._parse_response(
            response.content,
            slot_schema=slot_schema,
            llm_slot_schema=llm_slot_schema,
        )

    def _parse_response(
        self,
        content: str,
        *,
        slot_schema: SlotSchema,
        llm_slot_schema: SlotSchema | None = None,
    ) -> SlotExtractionResult:
        """Validate the LLM response shape before downstream validation consumes it.

        Accepts the compact array contract (``slots`` is a fixed-length array in schema order) and
        the legacy object contract (``slots`` maps slot names to values). ``slot_errors`` may be
        omitted when empty.
        """
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as error:
            raise SlotExtractionError("Slot extraction returned invalid JSON.", raw_content=content) from error

        if not isinstance(payload, dict):
            raise SlotExtractionError("Slot extraction must return a JSON object.", raw_content=content)

        llm_schema = llm_slot_schema or slot_schema
        expected_llm_names = [slot.name for slot in llm_schema.slots]
        expected_slot_names = {slot.name for slot in slot_schema.slots}
        raw_slots = payload.get("s") if "s" in payload else payload.get("slots")
        raw_slot_errors = payload.get("e") if "e" in payload else payload.get("slot_errors", [])
        if raw_slot_errors is None:
            raw_slot_errors = []
        if not isinstance(raw_slot_errors, list):
            raise SlotExtractionError("Slot extraction field 'slot_errors' must be an array.", raw_content=content)

        normalized_slots = self._parse_slots(
            raw_slots,
            expected_llm_names=expected_llm_names,
            raw_content=content,
        )
        slot_errors = [
            self._build_slot_error(
                item,
                expected_slot_names=expected_slot_names,
                raw_content=content,
            )
            for item in raw_slot_errors
        ]
        resolved_slots = self._resolve_slots(
            normalized_slots=normalized_slots,
            raw_slots=raw_slots,
            slot_schema=slot_schema,
        )
        return SlotExtractionResult(slots=resolved_slots, slot_errors=slot_errors)

    def _parse_slots(
        self,
        raw_slots: object,
        *,
        expected_llm_names: list[str],
        raw_content: str,
    ) -> dict[str, str | None]:
        """Normalize the ``slots`` field of either the array or the legacy object contract."""
        if isinstance(raw_slots, list):
            if len(raw_slots) > len(expected_llm_names):
                raise SlotExtractionError(
                    "Slot extraction returned too many slot values.",
                    raw_content=raw_content,
                )
            if len(raw_slots) < len(expected_llm_names):
                _LOGGER.warning(
                    "Slot extraction returned %d of %d slot values; missing values normalized to null.",
                    len(raw_slots),
                    len(expected_llm_names),
                )
            normalized: dict[str, str | None] = {}
            for index, slot_name in enumerate(expected_llm_names):
                slot_value = raw_slots[index] if index < len(raw_slots) else None
                if slot_value is not None and not isinstance(slot_value, str):
                    raise SlotExtractionError(
                        "Slot extraction slot values must be string or null.",
                        raw_content=raw_content,
                        slot_name=slot_name,
                    )
                normalized[slot_name] = slot_value
            return normalized
        if isinstance(raw_slots, dict):
            normalized = {}
            for slot_name in expected_llm_names:
                if slot_name not in raw_slots:
                    # Tolerate a model omitting an unprovided slot key: treat it as null so the
                    # downstream required-slot validation reports ``slot.not_provided`` instead of
                    # failing the whole extraction here.
                    _LOGGER.warning(
                        "Slot extraction response omitted slot key '%s'; normalized to null.",
                        slot_name,
                    )
                    normalized[slot_name] = None
                    continue
                slot_value = raw_slots[slot_name]
                if slot_value is not None and not isinstance(slot_value, str):
                    raise SlotExtractionError(
                        "Slot extraction slot values must be string or null.",
                        raw_content=raw_content,
                        slot_name=slot_name,
                    )
                normalized[slot_name] = slot_value
            return normalized
        raise SlotExtractionError(
            "Slot extraction field 'slots' must be an array or an object.",
            raw_content=raw_content,
        )

    @staticmethod
    def _resolve_slots(
        *,
        normalized_slots: dict[str, str | None],
        raw_slots: object,
        slot_schema: SlotSchema,
    ) -> dict[str, str | None]:
        """Merge extracted slots with deterministic derived slot values in schema order."""
        resolved: dict[str, str | None] = {}
        for slot in slot_schema.slots:
            if slot.derived is None:
                resolved[slot.name] = normalized_slots.get(slot.name)
                continue
            legacy_value = raw_slots.get(slot.name) if isinstance(raw_slots, dict) else None
            if isinstance(legacy_value, str) and legacy_value.strip():
                resolved[slot.name] = legacy_value
            elif slot.derived.value is not None:
                resolved[slot.name] = slot.derived.value
            else:
                resolved[slot.name] = None
        # Dynamic derived slots may reference another slot declared later in schema order.
        pending = [slot for slot in slot_schema.slots if slot.derived is not None and slot.derived.by]
        for _ in range(len(pending)):
            changed = False
            for slot in pending:
                if resolved.get(slot.name):
                    continue
                derived = slot.derived
                if derived is None or derived.by is None or not derived.values:
                    continue
                source = resolved.get(derived.by)
                if source is None or not source.strip():
                    continue
                resolved[slot.name] = _lookup_derived_value(derived.values, source)
                changed = True
            if not changed:
                break
        return resolved

    def _build_compact_slot_error(
        self,
        raw_error: list[object] | tuple[object, ...],
        *,
        expected_slot_names: set[str],
        raw_content: str,
    ) -> SlotValidationError:
        """Normalize one compact ``[slot_name, code, slot_label(, actual)]`` error entry."""
        if len(raw_error) not in (3, 4) or not all(isinstance(item, str) for item in raw_error):
            raise SlotExtractionError(
                "Slot extraction slot_errors arrays must contain 3 or 4 strings.",
                raw_content=raw_content,
            )
        slot_name = raw_error[0]
        raw_code = raw_error[1]
        slot_label = raw_error[2]
        if not isinstance(slot_name, str) or not isinstance(raw_code, str) or not isinstance(slot_label, str):
            raise SlotExtractionError(
                "Slot extraction slot_errors arrays must contain strings.",
                raw_content=raw_content,
            )
        code = COMPACT_SLOT_ERROR_CODES.get(raw_code, raw_code)
        if slot_name not in expected_slot_names:
            raise SlotExtractionError("Slot extraction returned unknown slot_error slot_name.", raw_content=raw_content)
        if code not in SUPPORTED_SLOT_ERROR_CODES:
            raise SlotExtractionError("Slot extraction returned unsupported slot_error code.", raw_content=raw_content)
        facts: dict[str, str] = {"slot_label": slot_label}
        if len(raw_error) == 4:
            actual = raw_error[3]
            if not isinstance(actual, str):
                raise SlotExtractionError(
                    "Slot extraction slot_errors arrays must contain strings.",
                    raw_content=raw_content,
                )
            facts["actual"] = actual
        return SlotValidationError(
            slot_name=slot_name,
            code=code,
            message="",
            facts=facts,
        )

    def _build_slot_error(
        self,
        raw_error: object,
        *,
        expected_slot_names: set[str],
        raw_content: str,
    ) -> SlotValidationError:
        """Normalize and validate one slot_error entry from the model response.

        Accepts both vocabularies: the catalog pair taught by the extraction prompt
        (``slot.not_provided`` / ``slot.constraint_violated`` with ``facts`` and no message, Java
        parity) and the legacy pair (``missing_input`` / ``invalid_value`` with ``message``).
        """
        if isinstance(raw_error, (list, tuple)):
            return self._build_compact_slot_error(
                raw_error,
                expected_slot_names=expected_slot_names,
                raw_content=raw_content,
            )
        if not isinstance(raw_error, dict):
            raise SlotExtractionError(
                "Slot extraction slot_errors items must be arrays or objects.",
                raw_content=raw_content,
            )

        slot_name = raw_error.get("slot_name")
        code = raw_error.get("code")
        facts = raw_error.get("facts")
        message = raw_error.get("message")

        if not isinstance(slot_name, str) or slot_name not in expected_slot_names:
            raise SlotExtractionError("Slot extraction returned unknown slot_error slot_name.", raw_content=raw_content)
        if code not in SUPPORTED_SLOT_ERROR_CODES:
            raise SlotExtractionError("Slot extraction returned unsupported slot_error code.", raw_content=raw_content)
        if facts is not None and not isinstance(facts, dict):
            raise SlotExtractionError("Slot extraction slot_errors facts must be an object.", raw_content=raw_content)
        if facts is not None and not all(
            isinstance(key, str) and isinstance(value, str) for key, value in facts.items()
        ):
            raise SlotExtractionError(
                "Slot extraction slot_errors facts must map strings to strings.",
                raw_content=raw_content,
            )
        if message is not None and (not isinstance(message, str) or not message.strip()):
            raise SlotExtractionError("Slot extraction returned empty slot_error message.", raw_content=raw_content)

        return SlotValidationError(
            slot_name=slot_name,
            code=str(code),
            message=message or "",
            facts={key: value for key, value in facts.items()} if isinstance(facts, dict) else None,
        )


def _lookup_derived_value(values: Mapping[str, str], source: str) -> str | None:
    """Look up one derived value by exact, trimmed, then case-insensitive source match."""
    if source in values:
        return values[source]
    stripped = source.strip()
    if stripped in values:
        return values[stripped]
    folded = stripped.casefold()
    for key, value in values.items():
        if key.strip().casefold() == folded:
            return value
    return None
