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


from a2a_t.common.prompt_resources.models import SlotDefinition, SlotSchema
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


class LegacyLLMClient:
    """Custom LLMClient written against the original protocol without ``reasoning_effort``."""

    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.calls = 0

    def structured(
        self,
        *,
        messages: list[dict[str, str]],
        json_schema: dict[str, object],
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self.calls += 1
        return LLMResponse(content=self._response_text, model="legacy-model", usage={}, metadata={})


class RecordingLLMClient:
    """LLM client recording whether the optional ``reasoning_effort`` kwarg was passed."""

    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.kwargs_calls: list[dict[str, object]] = []

    def structured(
        self,
        *,
        messages: list[dict[str, str]],
        json_schema: dict[str, object],
        **kwargs: object,
    ) -> LLMResponse:
        self.kwargs_calls.append(kwargs)
        return LLMResponse(content=self._response_text, model="recording-model", usage={}, metadata={})


def _slot(
    name: str,
    *,
    required: bool = False,
) -> SlotDefinition:
    return SlotDefinition(
        name=name,
        required=required,
        description=f"{name} description",
        example="",
        value_constraint="",
        type="string",
        allowed_values=None,
        range=None,
        pattern=None,
    )


def _extract(
    extractor: object,
    *,
    slot_schema: SlotSchema,
) -> object:
    from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

    assert isinstance(extractor, SlotExtractor)
    return extractor.extract(
        normalized_input="Analyze Site A.",
        reference=PromptReference(scenario_code="ran-energy-saving", language="en-US"),
        template_text="Site: {site}",
        slot_schema=slot_schema,
        system_prompt="Extract slots.",
        user_prompt="Return slots and slot errors.",
    )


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
            llm_client.calls[0]["json_schema"]["properties"]["slots"]["required"],
            [],
        )
        self.assertEqual(
            llm_client.calls[0]["json_schema"]["properties"]["slot_errors"]["items"]["properties"]["code"]["enum"],
            [
                "slot.not_provided",
                "slot.constraint_violated",
                "slot.intent_unclear",
                "missing_input",
                "invalid_value",
            ],
        )
        self.assertEqual(
            llm_client.calls[0]["json_schema"]["properties"]["slot_errors"]["items"]["properties"]["slot_name"]["enum"],
            ["site", "additional_notes"],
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

    # ------------------------------------------------------------------
    # Named contract: schema shape, optional slot_errors, flat error objects
    # ------------------------------------------------------------------

    def test_schema_uses_named_slots_required_errors_and_flat_fields(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        llm_client = FakeLLMClient('{"slots":{"site":"Site A","additional_notes":null},"slot_errors":[]}')
        extractor = SlotExtractor(llm_client=llm_client)
        slot_schema = SlotSchema(
            scenario_code="ran-energy-saving",
            slots=[
                _slot("site", required=True),
                _slot("additional_notes"),
            ],
        )

        result = _extract(extractor, slot_schema=slot_schema)

        schema = llm_client.calls[0]["json_schema"]
        self.assertEqual(schema["required"], ["slots", "slot_errors"])
        slots_schema = schema["properties"]["slots"]
        self.assertEqual(slots_schema["required"], [])
        self.assertEqual(sorted(slots_schema["properties"]), ["additional_notes", "site"])
        error_props = schema["properties"]["slot_errors"]["items"]["properties"]
        self.assertEqual(error_props["slot_name"]["enum"], ["site", "additional_notes"])
        self.assertIn("slot_label", error_props)
        self.assertIn("actual", error_props)
        self.assertIn("facts", error_props)
        self.assertIn("message", error_props)
        self.assertEqual(schema["properties"]["slot_errors"]["items"]["required"], ["slot_name", "code"])
        user_content = llm_client.calls[0]["messages"][1]["content"]
        self.assertIn("name: additional_notes", user_content)
        self.assertIn("name: site", user_content)
        self.assertEqual(result.slots, {"site": "Site A", "additional_notes": None})

    def test_slot_errors_key_may_be_omitted_or_null(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site", required=True)])
        for content in ('{"slots":{"site":"Site A"}}', '{"slots":{"site":"Site A"},"slot_errors":null}'):
            result = _extract(
                SlotExtractor(llm_client=FakeLLMClient(content)),
                slot_schema=slot_schema,
            )
            self.assertEqual(result.slot_errors, [])

    def test_flat_slot_error_fields_are_folded_into_facts(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])
        content = (
            '{"slots":{"site":null},"slot_errors":[{"slot_name":"site",'
            '"code":"slot.constraint_violated","slot_label":"Site","actual":"bad"}]}'
        )

        result = _extract(
            SlotExtractor(llm_client=FakeLLMClient(content)),
            slot_schema=slot_schema,
        )

        self.assertEqual(
            result.slot_errors,
            [
                SlotValidationError(
                    slot_name="site",
                    code="slot.constraint_violated",
                    message="",
                    facts={"slot_label": "Site", "actual": "bad"},
                )
            ],
        )

    def test_flat_fields_override_legacy_nested_facts(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])
        content = (
            '{"slots":{"site":null},"slot_errors":[{"slot_name":"site","code":"slot.not_provided",'
            '"facts":{"slot_label":"Old","actual":"old"},"slot_label":"New","actual":"new"}]}'
        )

        result = _extract(
            SlotExtractor(llm_client=FakeLLMClient(content)),
            slot_schema=slot_schema,
        )

        self.assertEqual(result.slot_errors[0].facts, {"slot_label": "New", "actual": "new"})

    def test_slot_error_rejects_non_string_flat_field_and_non_object_item(self) -> None:
        from a2a_t.prompt.analysis.errors import SlotExtractionError
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])
        bad_payloads = (
            '{"slots":{"site":null},"slot_errors":[{"slot_name":"site","code":"slot.not_provided","slot_label":1}]}',
            '{"slots":{"site":null},"slot_errors":[["site","np"]]}',
            '{"slots":{"site":null},"slot_errors":[{"slot_name":"unknown","code":"slot.not_provided"}]}',
        )
        for content in bad_payloads:
            with self.assertRaises(SlotExtractionError):
                _extract(
                    SlotExtractor(llm_client=FakeLLMClient(content)),
                    slot_schema=slot_schema,
                )

    def test_rejects_positional_s_e_format(self) -> None:
        from a2a_t.prompt.analysis.errors import SlotExtractionError
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])

        with self.assertRaises(SlotExtractionError):
            _extract(
                SlotExtractor(llm_client=FakeLLMClient('{"s":["Site A"],"e":[]}')),
                slot_schema=slot_schema,
            )

    # ------------------------------------------------------------------
    # Per-call reasoning effort opt-in
    # ------------------------------------------------------------------

    def test_default_extractor_does_not_pass_reasoning_effort_to_legacy_client(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        llm_client = LegacyLLMClient('{"slots":{"site":"Site A"}}')
        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])

        result = _extract(
            SlotExtractor(llm_client=llm_client),
            slot_schema=slot_schema,
        )

        self.assertEqual(result.slots, {"site": "Site A"})
        self.assertEqual(llm_client.calls, 1)

    def test_explicit_reasoning_effort_is_passed_as_kwarg(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        llm_client = RecordingLLMClient('{"slots":{"site":"Site A"}}')
        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])

        _extract(
            SlotExtractor(llm_client=llm_client, reasoning_effort="none"),
            slot_schema=slot_schema,
        )

        self.assertEqual(llm_client.kwargs_calls[0].get("reasoning_effort"), "none")

    def test_default_extractor_passes_no_reasoning_effort_kwarg(self) -> None:
        from a2a_t.prompt.analysis.slot_extractor import SlotExtractor

        llm_client = RecordingLLMClient('{"slots":{"site":"Site A"}}')
        slot_schema = SlotSchema(scenario_code="ran-energy-saving", slots=[_slot("site")])

        _extract(
            SlotExtractor(llm_client=llm_client),
            slot_schema=slot_schema,
        )

        self.assertNotIn("reasoning_effort", llm_client.kwargs_calls[0])


if __name__ == "__main__":
    unittest.main()
