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

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


from a2a_t.common.prompt_resources.models import DerivedSlot, SlotDefinition, SlotSchema
from a2a_t.llm.models import LLMResponse
from a2a_t.prompt.common.models import PromptReference
from a2a_t.prompt.validation.models import SlotValidationError


class FakeLLMClient:
    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.calls: list[dict[str, object]] = []

    def structured(
        self, *, messages: list[dict[str, str]], json_schema: dict[str, object], **kwargs: object
    ) -> LLMResponse:
        self.calls.append({"messages": messages, "json_schema": json_schema, "kwargs": kwargs})
        return LLMResponse(content=self._response_text, model="fake-model", usage={}, metadata={})


class SlotExtractorTest(unittest.TestCase):
    def test_extract_calls_structured_with_dynamic_schema_and_system_user_messages(self) -> None:
        llm_client = FakeLLMClient(
            (
                '{"slots": {"site": "Site A", "additional_notes": null}, '
                '"slot_errors": [{"slot_name": "additional_notes", "code": "missing_input", "message": "optional"}]}'
            )
        )

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(
            scenario_code="ran-energy-saving",
            slots=[
                SlotDefinition(
                    name="site",
                    required=True,
                    description="Site name",
                    example="Site A",
                    value_constraint="Must be a concrete site name.",
                    type="string",
                    allowed_values=None,
                    range=None,
                    pattern=None,
                ),
                SlotDefinition(
                    name="additional_notes",
                    required=False,
                    description="Additional notes",
                    example="Focus on power system",
                    value_constraint="Free-form notes.",
                    type="string",
                    allowed_values=None,
                    range=None,
                    pattern=None,
                ),
            ],
        )
        extractor = SlotExtractor(llm_client=llm_client)

        result = extractor.extract(
            normalized_input="Analyze Site A and focus on power system.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}\nNotes: {additional_notes}",
            slot_schema=slot_schema,
            system_prompt="Extract slots.",
            user_prompt="Return slots and slot errors.",
        )

        self.assertEqual(
            result.slots,
            {
                "site": "Site A",
                "additional_notes": None,
            },
        )
        self.assertEqual(
            result.slot_errors,
            [
                SlotValidationError(
                    slot_name="additional_notes",
                    code="missing_input",
                    message="optional",
                )
            ],
        )
        self.assertEqual(len(llm_client.calls), 1)
        self.assertEqual(len(llm_client.calls[0]["messages"]), 2)
        self.assertEqual(llm_client.calls[0]["messages"][0]["role"], "system")
        self.assertEqual(llm_client.calls[0]["messages"][1]["role"], "user")
        self.assertIn("Extract slots.", llm_client.calls[0]["messages"][0]["content"])
        self.assertIn("Return slots and slot errors.", llm_client.calls[0]["messages"][1]["content"])
        self.assertIn("Analyze Site A and focus on power system.", llm_client.calls[0]["messages"][1]["content"])
        self.assertNotIn("[template]", llm_client.calls[0]["messages"][1]["content"])
        self.assertEqual(
            llm_client.calls[0]["json_schema"]["properties"]["s"],
            {
                "type": "array",
                "items": {"type": ["string", "null"]},
                "minItems": 2,
                "maxItems": 2,
            },
        )
        self.assertEqual(llm_client.calls[0]["kwargs"]["reasoning_effort"], "none")
        self.assertEqual(
            llm_client.calls[0]["json_schema"]["properties"]["e"],
            {
                "type": "array",
                "items": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 3,
                    "maxItems": 4,
                },
            },
        )

    def test_extract_rejects_invalid_slot_error_code(self) -> None:
        llm_client = FakeLLMClient(
            (
                '{"slots": {"site": "Site A"}, '
                '"slot_errors": [{"slot_name": "site", "code": "bad_code", "message": "bad"}]}'
            )
        )

        from a2a_t.prompt.analysis.errors import SlotExtractionError
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)

        with self.assertRaises(SlotExtractionError):
            extractor.extract(
                normalized_input="Analyze Site A.",
                reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
                template_text="Site: {site}",
                slot_schema=SlotSchema(
                    scenario_code="ran-energy-saving",
                    slots=[
                        SlotDefinition(
                            name="site",
                            required=True,
                            description="Site name",
                            example="Site A",
                            value_constraint="Must be a concrete site name.",
                            type="string",
                            allowed_values=None,
                            range=None,
                            pattern=None,
                        )
                    ],
                ),
                system_prompt="Extract slots.",
                user_prompt="Return slots and slot errors.",
            )

    def test_extract_accepts_catalog_code_with_facts_and_without_message(self) -> None:
        llm_client = FakeLLMClient(
            (
                '{"slots": {"site": null}, '
                '"slot_errors": [{"slot_name": "site", "code": "slot.not_provided", '
                '"facts": {"slot_label": "Site name"}}]}'
            )
        )

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)

        result = extractor.extract(
            normalized_input="Analyze Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="Must be a concrete site name.",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    )
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots and slot errors.",
        )

        self.assertEqual(result.slot_errors, [
            SlotValidationError(
                slot_name="site",
                code="slot.not_provided",
                message="",
                facts={"slot_label": "Site name"},
            )
        ])

    def test_extract_normalizes_omitted_slot_keys_to_null(self) -> None:
        llm_client = FakeLLMClient(('{"slots": {"site": "Site A"}, "slot_errors": []}'))

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)

        result = extractor.extract(
            normalized_input="Analyze Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}\nNotes: {additional_notes}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="Must be a concrete site name.",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                    SlotDefinition(
                        name="additional_notes",
                        required=False,
                        description="Additional notes",
                        example="Focus on power system",
                        value_constraint="Free-form notes.",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots and slot errors.",
        )

        self.assertEqual(result.slots, {"site": "Site A", "additional_notes": None})
        self.assertEqual(result.slot_errors, [])

    def test_extract_ignores_unknown_slot_key_in_slots_payload(self) -> None:
        llm_client = FakeLLMClient(('{"slots": {"site": "Site A", "unexpected_slot": "bad"}, "slot_errors": []}'))

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)

        result = extractor.extract(
            normalized_input="Analyze Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="Must be a concrete site name.",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    )
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots and slot errors.",
        )

        self.assertEqual(
            result.slots,
            {
                "site": "Site A",
            },
        )
        self.assertEqual(result.slot_errors, [])


if __name__ == "__main__":
    unittest.main()


class CompactSlotContractTest(unittest.TestCase):
    def test_extract_accepts_compact_array_and_omitted_slot_errors(self) -> None:
        llm_client = FakeLLMClient('{"slots":["Site A",null]}')

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)
        result = extractor.extract(
            normalized_input="Analyze Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}\nNotes: {additional_notes}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                    SlotDefinition(
                        name="additional_notes",
                        required=False,
                        description="Notes",
                        example="",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots.",
        )

        self.assertEqual(result.slots, {"site": "Site A", "additional_notes": None})
        self.assertEqual(result.slot_errors, [])

    def test_extract_omits_derived_slots_from_the_llm_call_and_resolves_them(self) -> None:
        llm_client = FakeLLMClient('{"slots":["Create","Site A"]}')

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)
        result = extractor.extract(
            normalized_input="Create a task for Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Op: {operation_type}\nDesc: {description}\nReport: {report}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="operation_type",
                        required=True,
                        description="Operation type",
                        example="Create",
                        value_constraint="",
                        type="string",
                        allowed_values=["Create", "Modify"],
                        range=None,
                        pattern=None,
                    ),
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                    SlotDefinition(
                        name="description",
                        required=True,
                        description="Derived description",
                        example="",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                        derived=DerivedSlot(
                            by="operation_type",
                            values={"Create": "Create description", "Modify": "Modify description"},
                        ),
                    ),
                    SlotDefinition(
                        name="report",
                        required=False,
                        description="Derived report",
                        example="",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                        derived=DerivedSlot(value="Fixed report"),
                    ),
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots.",
        )

        self.assertEqual(
            result.slots,
            {
                "operation_type": "Create",
                "site": "Site A",
                "description": "Create description",
                "report": "Fixed report",
            },
        )
        slots_schema = llm_client.calls[0]["json_schema"]["properties"]["s"]
        self.assertEqual((slots_schema["minItems"], slots_schema["maxItems"]), (2, 2))


    def test_extract_accepts_compact_slot_error_arrays(self) -> None:
        llm_client = FakeLLMClient(
            (
                '{"slots":["Site A",null],'
                '"slot_errors":[["additional_notes","slot.constraint_violated","Notes","bad note"]]}'
            )
        )

        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        extractor = SlotExtractor(llm_client=llm_client)
        result = extractor.extract(
            normalized_input="Analyze Site A.",
            reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
            template_text="Site: {site}",
            slot_schema=SlotSchema(
                scenario_code="ran-energy-saving",
                slots=[
                    SlotDefinition(
                        name="site",
                        required=True,
                        description="Site name",
                        example="Site A",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                    SlotDefinition(
                        name="additional_notes",
                        required=False,
                        description="Notes",
                        example="",
                        value_constraint="",
                        type="string",
                        allowed_values=None,
                        range=None,
                        pattern=None,
                    ),
                ],
            ),
            system_prompt="Extract slots.",
            user_prompt="Return slots.",
        )

        self.assertEqual(
            result.slot_errors,
            [
                SlotValidationError(
                    slot_name="additional_notes",
                    code="slot.constraint_violated",
                    message="",
                    facts={"slot_label": "Notes", "actual": "bad note"},
                )
            ],
        )
