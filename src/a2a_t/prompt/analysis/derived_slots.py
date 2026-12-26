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

"""Deterministic slot filling driven by ``x-a2at-derived`` schema metadata."""

from __future__ import annotations

from a2a_t.common.prompt_resources.models import DerivedSlot, SlotSchema

_MAX_DERIVATION_PASSES = 8


def resolve_derived_slots(
    *,
    normalized_slots: dict[str, str | None],
    slot_schema: SlotSchema,
) -> dict[str, str | None]:
    """Fill LLM-independent slots deterministically and return the complete slot map.

    A derived slot keeps a non-empty value returned by the LLM (backward compatibility with old
    prompts or custom responses). Otherwise a fixed ``value`` is filled, or the source slot
    named by ``by`` selects a value from ``values`` with exact, trimmed, then case-folded
    matching. A missing or unmatched source leaves the slot ``None``: values are never guessed.
    Derivation runs in schema order and repeats until stable (bounded), so one derived slot may
    feed another.
    """
    resolved: dict[str, str | None] = dict(normalized_slots)
    derived_slots = [slot for slot in slot_schema.slots if slot.derived is not None]
    if not derived_slots:
        return resolved

    for _ in range(_MAX_DERIVATION_PASSES):
        changed = False
        for slot in derived_slots:
            derived = slot.derived
            if derived is None:
                continue
            current = resolved.get(slot.name)
            if isinstance(current, str) and current.strip():
                continue
            value = _derived_value(derived=derived, resolved=resolved)
            if value is not None and resolved.get(slot.name) != value:
                resolved[slot.name] = value
                changed = True
        if not changed:
            break
    return resolved


def _derived_value(*, derived: DerivedSlot, resolved: dict[str, str | None]) -> str | None:
    if derived.value is not None:
        return derived.value
    if not derived.by or not derived.values:
        return None
    source_value = resolved.get(derived.by)
    if not isinstance(source_value, str) or not source_value.strip():
        return None
    return _match_value(source_value, derived.values)


def _match_value(source_value: str, values: dict[str, str]) -> str | None:
    if source_value in values:
        return values[source_value]
    trimmed = source_value.strip()
    if trimmed in values:
        return values[trimmed]
    folded = trimmed.casefold()
    for candidate, derived_value in values.items():
        if candidate.casefold() == folded:
            return derived_value
    return None
