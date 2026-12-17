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

from a2a_t.common.prompt_resources.models import SlotSchema


class AnalysisJsonSchemaBuilder:
    """Build JSON schemas that constrain prompt analysis model outputs."""

    def build_scenario_recognition_schema(self) -> dict[str, object]:
        """Return the schema expected from scenario recognition."""
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["matched", "scenario_code", "error_message"],
            "properties": {
                "matched": {"type": "boolean"},
                "scenario_code": {"type": ["string", "null"]},
                "error_message": {"type": ["string", "null"]},
            },
        }

    def build_slot_extraction_schema(self, *, slot_schema: SlotSchema) -> dict[str, object]:
        """Return the compact schema expected from slot extraction for a given slot schema.

        ``slots`` is a fixed-length array of values in schema order; the caller maps each index
        back to its slot name. ``slot_errors`` is optional and omitted when there are no errors.
        """
        slot_names = [slot.name for slot in slot_schema.slots]
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["s"],
            "properties": {
                "s": {
                    "type": "array",
                    "items": {"type": ["string", "null"]},
                    "minItems": len(slot_names),
                    "maxItems": len(slot_names),
                },
                "e": {
                    "type": "array",
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 3,
                        "maxItems": 4,
                    },
                },
            },
        }
