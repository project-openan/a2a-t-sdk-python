"""Normalized comparisons of the expected intent and Task-T prompt.

The expected values in the source workbook use a notation the SDK does not have to reproduce
character for character (``10 Mbps`` vs ``10Mbps``, ``08:00-12:00`` vs the expanded hourly form).
The comparators therefore normalize the business meaning first and report one diff per field or
section, leaving the raw values in the report for inspection.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from console.tester.corpus.intent_schema import CORPUS_INTENT_KEYS
from console.tester.messages import TesterMessages

#: Task-T sections compared after text normalization.
NORMALIZED_TASK_T_SECTIONS: Final[tuple[str, ...]] = ("Task Context",)

#: Task-T sections kept only for human inspection (fixed template prose).
RECORD_ONLY_TASK_T_SECTIONS: Final[tuple[str, ...]] = (
    "Task Description",
    "Terminology Explanation",
    "Expected Output",
)

#: Every section a converted input must carry.
TASK_T_SECTIONS: Final[tuple[str, ...]] = (
    "Operation Type",
    "Task Type",
    "Task Description",
    "Task Object",
    "Task Target",
    "Task Context",
    "Terminology Explanation",
    "Expected Output",
)

#: Sections the tester compares, in template order. The trailing terminology and expected-output
#: prose is fixed reference text, not a per-case value, so it is left out of the section table.
TASK_T_COMPARE_SECTIONS: Final[tuple[str, ...]] = (
    "Operation Type",
    "Task Type",
    "Task Description",
    "Task Object",
    "Task Target",
    "Task Context",
)

_SECTION_RE: Final[re.Pattern[str]] = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
#: Optional seconds of a time value. It must not swallow the rate of a segment such as
#: ``{08:00-24:00:10Mbps}``: ``:10`` there is the rate, not seconds. A following rate unit or a
#: following letter/number therefore rejects the optional group, leaving the value as minutes.
_OPTIONAL_SECONDS: Final[str] = (
    r"(?::\d{2}(?![0-9A-Za-z])(?!\s*(?:[Mm]bps|[Mm]bit|[Mm])\b))?"
)
_TIME_PAIR_RE: Final[re.Pattern[str]] = re.compile(
    r"(\d{1,2}):(\d{2})"
    + _OPTIONAL_SECONDS
    + r"\s*(?:-|~|–|—|to)\s*(\d{1,2}):(\d{2})"
    + _OPTIONAL_SECONDS
)
_NUMBER_RE: Final[re.Pattern[str]] = re.compile(r"([0-9]+(?:\.[0-9]+)?)")
_RATE_RE: Final[re.Pattern[str]] = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:Mbps|Mbit/s|Mbit|M)\b", re.IGNORECASE
)

_RAT_ALIASES: Final[dict[str, str]] = {
    "ALL": "ALL",
    "LTE": "LTE",
    "4G": "LTE",
    "E-UTRAN": "LTE",
    "EUTRAN": "LTE",
    "NR": "NR",
    "5G": "NR",
    "NG-RAN": "NR",
    "NGRAN": "NR",
    "LNR": "ALL",
}

_SITE_PREFIXES: Final[tuple[str, ...]] = ("ne ", "base station ", "site ")

#: Leaf fields of one area-level zone target, in display order.
_ZONE_FIELDS: Final[tuple[str, ...]] = (
    "Guaranteed throughput target",
    "Effective time period",
)

#: Leaf fields of one site-level scenario entry, in display order.
_SCENARIO_FIELDS: Final[tuple[str, ...]] = (
    "Site list",
    "Guaranteed throughput target by site",
    "Scenario",
    "Scenario period",
)


#: Status of one comparison row (a flattened intent leaf or one Task-T section).
INTENT_ROW_SAME: Final[str] = "same"
INTENT_ROW_CHANGED: Final[str] = "changed"
INTENT_ROW_MISSING: Final[str] = "missing"
INTENT_ROW_ADDED: Final[str] = "added"
#: Fixed template prose: shown for inspection and never part of a pass/fail decision.
INTENT_ROW_RECORDED: Final[str] = "recorded"


@dataclass(frozen=True)
class Diff:
    """One field or section whose normalized expected and actual values differ."""

    path: str
    expected: object
    actual: object
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation used by the report."""
        return {
            "path": self.path,
            "expected": self.expected,
            "actual": self.actual,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CompareRow:
    """One comparison row: a flattened intent leaf or one Task-T section.

    ``status`` is the verbatim comparison (whitespace and line breaks ignored). ``verdict`` is the
    optional semantic comparison: the Task-T comparators normalize notation and phrasing before
    deciding a pass/fail, and that reading is reported next to the verbatim one instead of
    replacing it. Intent rows keep ``verdict`` empty and their ``status`` is already semantic.
    """

    path: str
    expected: object
    actual: object
    status: str
    reason: str = ""
    verdict: str = ""

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation used by the tester table."""
        return {
            "path": self.path,
            "expected": self.expected,
            "actual": self.actual,
            "status": self.status,
            "reason": self.reason,
            "verdict": self.verdict,
        }


def parse_sections(text: str) -> dict[str, str]:
    """Split one Task-T prompt into ``## Heading`` sections."""
    return dict(parse_sections_ordered(text))


def parse_sections_ordered(text: str) -> tuple[tuple[str, str], ...]:
    """Split one markdown message into its ``## Heading`` sections, in document order.

    A negotiation message is judged by its sections, so the order matters: a proposal that carries
    the right headings in the wrong order is a different message. Duplicate headings keep their
    first position and are reported once, matching :func:`parse_sections`.
    """
    matches = list(_SECTION_RE.finditer(text))
    sections: list[tuple[str, str]] = []
    seen: set[str] = set()
    for index, match in enumerate(matches):
        title = match.group(1).strip()
        if title in seen:
            continue
        seen.add(title)
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((title, text[start:end].strip()))
    return tuple(sections)


#: Percentages a negotiation message states (a power-saving ratio, a gain target).
_PERCENT_RE: Final[re.Pattern[str]] = re.compile(r"(\d+(?:\.\d+)?)\s*%")
#: The ``between 08:00 and 18:00`` form. :data:`_TIME_PAIR_RE` accepts ``to`` and the dash forms
#: only; a negotiation message paraphrases a window with ``between … and …`` often enough that the
#: fact set has to read it, while the Task Context normalizer stays untouched (a bare pair of
#: timestamps joined by ``and`` is ambiguous in prose).
_BETWEEN_TIME_RE: Final[re.Pattern[str]] = re.compile(
    r"between\s+(\d{1,2}):(\d{2})(?::\d{2})?\s+and\s+(\d{1,2}):(\d{2})(?::\d{2})?",
    re.IGNORECASE,
)
#: Conclusion words of a negotiation message. They are business facts, not prose: an expected
#: ``Accept`` must not be satisfied by a message that concludes ``Reject``.
_NEGOTIATION_CONCLUSIONS: Final[frozenset[str]] = frozenset(
    {"accept", "reject", "abort", "feasible", "infeasible"}
)
_CJK_RE: Final[re.Pattern[str]] = re.compile(r"[一-鿿]")
_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9.+\-/]*")


def business_facts(text: str) -> frozenset[str]:
    """Return the normalized business facts a free-form message states.

    Prose differs between renderings of the same requirement (``please reduce the target from
    5 Mbps to 2 Mbps`` vs ``Reduce throughput target from 5Mbps to 2Mbps``), so a negotiation
    expectation is judged on what it *states* instead of how it is phrased: rates, time windows
    and their hours, site identifiers, percentages and the conclusion word. The facts of the
    expected text must all appear in the observed text; extra observed facts are allowed.
    """
    value = unicodedata.normalize("NFKC", str(text or ""))
    facts: set[str] = set()
    for match in _RATE_RE.finditer(value):
        facts.add(f"rate:{normalize_number(match.group(1))}")
    for match in _PERCENT_RE.finditer(value):
        facts.add(f"percent:{normalize_number(match.group(1))}")
    for match in (*_TIME_PAIR_RE.finditer(value), *_BETWEEN_TIME_RE.finditer(value)):
        start = f"{int(match.group(1)):02d}:{int(match.group(2)):02d}"
        end = f"{int(match.group(3)):02d}:{int(match.group(4)):02d}"
        facts.add(f"window:{start}-{end}")
        for hour in time_period_hours(f"{start}-{end}"):
            facts.add(f"hour:{hour:02d}")
    for match in _SITE_RE.finditer(value):
        facts.add(f"site:{_normalize_site_text(match.group(0))}")
    lowered = value.lower()
    for word in _NEGOTIATION_CONCLUSIONS:
        if re.search(rf"\b{word}\b", lowered):
            facts.add(f"conclusion:{word}")
    return frozenset(facts)


def free_text_tokens(text: str) -> frozenset[str]:
    """Return the word-order-insensitive tokens of a message that states no business fact.

    Used as the fallback comparison for a short plain-language expectation (for example the
    vendor's ``Not feasible, please confirm``): every expected token must appear in the
    observed text.
    """
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    value = re.sub(r"[`*_#>\[\]()]", " ", value)
    tokens = set(_WORD_RE.findall(value))
    tokens.update(_CJK_RE.findall(value))
    return frozenset(token for token in tokens if token not in _CONTEXT_STOPWORDS)


def normalize_number(value: object) -> str:
    """Return a numeric literal without its trailing zeros (``10.0`` and ``10`` are equal)."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return text.lower()
    return f"{number:g}"


def _normalize_site_text(value: str) -> str:
    text = value.strip().lower()
    for prefix in _SITE_PREFIXES:
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def intent_shape(value: object) -> object:
    """Return the structure of one intent document: keys, nesting and value types.

    Values are not part of the shape, so ``10 Mbps`` and ``10Mbps`` share it. Mapping keys are
    sorted and array elements are sorted, because JSON object order and list order are not
    structure: the comparison asks whether the same fields are present at the same depth with the
    same kinds of values.
    """
    if isinstance(value, Mapping):
        return ("object", tuple(sorted((str(key), intent_shape(item)) for key, item in value.items())))
    if isinstance(value, list | tuple):
        return ("array", tuple(sorted((intent_shape(item) for item in value), key=repr)))
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, str):
        return "string"
    if value is None:
        return "null"
    return "string"


def structure_equal(expected: object, actual: object) -> bool:
    """Return whether two JSON documents share keys, nesting and value types."""
    return intent_shape(expected) == intent_shape(actual)


def structure_diffs(expected: object, actual: object) -> list[dict[str, object]]:
    """Return one row per key/type difference between two JSON documents.

    Used next to the semantic diff so a reading that says the same thing in a different shape is
    visible instead of being folded into an "everything matches" verdict. Array order is not a
    structure difference; only a differing element shape is reported.
    """
    rows: list[dict[str, object]] = []
    _walk_structure(expected, actual, "", rows)
    return rows


def _walk_structure(
    expected: object,
    actual: object,
    path: str,
    rows: list[dict[str, object]],
) -> None:
    """Collect the missing, added and retyped nodes below ``path``.

    The row carries machine codes (``field`` / ``array`` / ``type``, ``present`` / ``missing``)
    rather than prose; the exporter renders them in the batch's language.
    """
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        for key, value in expected.items():
            child = _structure_path(path, str(key))
            if key not in actual:
                rows.append(_structure_row(child, "field", "present", "missing"))
            else:
                _walk_structure(value, actual[key], child, rows)
        for key in actual:
            if key not in expected:
                rows.append(_structure_row(_structure_path(path, str(key)), "field", "missing", "present"))
        return
    if isinstance(expected, list | tuple) and isinstance(actual, list | tuple):
        expected_shapes = sorted((intent_shape(item) for item in expected), key=repr)
        actual_shapes = sorted((intent_shape(item) for item in actual), key=repr)
        if expected_shapes != actual_shapes:
            if len(expected) == len(actual):
                # Equal length: name the nested difference instead of a kind-count summary that
                # would read the same on both sides when only a nested value type changed.
                for index, (expected_item, actual_item) in enumerate(zip(expected, actual, strict=True)):
                    _walk_structure(
                        expected_item, actual_item, f"{path or '<root>'}[{index}]", rows
                    )
            else:
                rows.append(
                    _structure_row(
                        path or "<root>",
                        "array",
                        _shape_summary(expected_shapes),
                        _shape_summary(actual_shapes),
                    )
                )
        return
    expected_kind = _shape_kind(expected)
    actual_kind = _shape_kind(actual)
    if expected_kind != actual_kind:
        rows.append(_structure_row(path or "<root>", "type", expected_kind, actual_kind))


def _structure_path(path: str, key: str) -> str:
    """Append one mapping key to a JSON path."""
    return f"{path}.{key}" if path else key


def _structure_row(path: str, kind: str, expected: str, actual: str) -> dict[str, object]:
    """Build one structure difference row in the shared diff shape."""
    return {"path": path, "kind": kind, "expected": expected, "actual": actual}


def _shape_kind(value: object) -> str:
    """Return the type name of one JSON value."""
    shape = intent_shape(value)
    if isinstance(shape, tuple):
        return str(shape[0])
    return str(shape)


def _shape_summary(shapes: Sequence[object]) -> str:
    """Summarize a sorted list of element shapes as counts by kind.

    The string uses JSON type names and language-neutral punctuation; an empty array is the
    ``empty`` code the exporter renders as a word.
    """
    counts: dict[str, int] = {}
    for shape in shapes:
        kind = str(shape[0]) if isinstance(shape, tuple) else str(shape)
        counts[kind] = counts.get(kind, 0) + 1
    return ", ".join(f"{kind}×{count}" for kind, count in sorted(counts.items())) or "empty"


def flatten_intent(
    expected: Mapping[str, object],
    actual: Mapping[str, object],
    *,
    messages: TesterMessages | None = None,
) -> list[CompareRow]:
    """Return every leaf of the 11-key intent as one comparison row.

    Scalar keys stay one row. The two nested arrays (area-level zone targets and site-level
    scenario targets) are flattened to their leaf fields, so a changed rate inside one segment is
    reported at ``...by zone[0].Guaranteed throughput target`` instead of hiding inside the whole
    array. Entries are paired after sorting by their business identity (effective period, site
    list), which keeps the comparison insensitive to array order.
    """
    resolved = messages if messages is not None else TesterMessages()
    rows: list[CompareRow] = []
    for key in CORPUS_INTENT_KEYS:
        rows.extend(_intent_key_rows(key, expected.get(key), actual.get(key), resolved))
    return rows


def compare_intent(
    expected: Mapping[str, object],
    actual: Mapping[str, object],
    *,
    messages: TesterMessages | None = None,
) -> list[Diff]:
    """Compare the 11 expected intent keys leaf by leaf after normalization."""
    return [
        Diff(
            path=row.path,
            expected=row.expected,
            actual=row.actual,
            reason=row.reason,
        )
        for row in flatten_intent(expected, actual, messages=messages)
        if row.verdict != INTENT_ROW_SAME
    ]


def _intent_key_rows(
    key: str,
    expected: object,
    actual: object,
    messages: TesterMessages,
) -> list[CompareRow]:
    """Flatten one top-level intent key."""
    path = f"intent.{key}"
    if key == "Guaranteed throughput target by zone":
        return _zone_list_rows(path, expected, actual, messages)
    if key == "Scenario-based energy saving":
        return _scenario_list_rows(path, expected, actual, messages)
    return [
        _intent_row(
            path,
            expected,
            actual,
            lambda value: _normalize_intent_value(key, value),
            messages=messages,
        )
    ]


def _intent_row(
    path: str,
    expected: object,
    actual: object,
    normalizer: Callable[[object], object],
    *,
    forced: str | None = None,
    messages: TesterMessages,
) -> CompareRow:
    """Build one row: the verdict comes from normalized values, the status from the raw ones.

    ``forced`` states a missing or added row, where both readings agree. Otherwise the verbatim
    status only ignores whitespace and line breaks, so a value the normalizer accepts (``10 Mbps``
    vs ``10Mbps``) still shows as a verbatim difference explained in the ``verdict`` column.
    """
    expected_normalized = normalizer(expected)
    actual_normalized = normalizer(actual)
    if forced == INTENT_ROW_MISSING:
        verdict, reason = INTENT_ROW_MISSING, messages.get("compare_missing")
    elif forced == INTENT_ROW_ADDED:
        verdict, reason = INTENT_ROW_ADDED, messages.get("compare_added")
    elif expected_normalized == actual_normalized:
        verdict = INTENT_ROW_SAME
        reason = "" if _verbatim_equal(expected, actual) else messages.get("compare_normalized_equal")
    elif actual is None:
        verdict, reason = INTENT_ROW_MISSING, messages.get("compare_missing")
    elif expected is None:
        verdict, reason = INTENT_ROW_ADDED, messages.get("compare_added")
    else:
        verdict, reason = INTENT_ROW_CHANGED, messages.get("compare_normalized_different")
    if verdict in (INTENT_ROW_MISSING, INTENT_ROW_ADDED):
        status = verdict
    else:
        status = INTENT_ROW_SAME if _verbatim_equal(expected, actual) else INTENT_ROW_CHANGED
    return CompareRow(path, expected, actual, status, reason, verdict)


def _zone_list_rows(
    path: str,
    expected: object,
    actual: object,
    messages: TesterMessages,
) -> list[CompareRow]:
    """Flatten the area-level zone target array (each entry has a rate and a period)."""
    expected_entries = _sorted_entries(expected, _zone_sort_key)
    actual_entries = _sorted_entries(actual, _zone_sort_key)
    if not expected_entries and not actual_entries:
        return [
            _intent_row(
                path,
                expected if expected is not None else [],
                actual if actual is not None else [],
                _normalize_zone_targets,
                messages=messages,
            )
        ]
    if (
        expected_entries
        and actual_entries
        and not _verbatim_equal(expected, actual)
        and _zone_lists_equivalent(expected_entries, actual_entries)
    ):
        # The same schedule may be written as two adjacent segments or as one merged segment.
        # Pairing entries by index would report the merge as "missing + changed", so the business
        # meaning is compared first: same rate over the same hours is one target, whatever
        # segmentation the downstream chose. A verbatim-equal list keeps its per-leaf rows so the
        # serialized comparison still names every field.
        return [
            CompareRow(
                path,
                expected if expected is not None else [],
                actual if actual is not None else [],
                INTENT_ROW_CHANGED,
                messages.get("compare_segmented_list"),
                INTENT_ROW_SAME,
            )
        ]
    rows: list[CompareRow] = []
    for index in range(max(len(expected_entries), len(actual_entries))):
        expected_entry = expected_entries[index] if index < len(expected_entries) else None
        actual_entry = actual_entries[index] if index < len(actual_entries) else None
        entry_path = f"{path}[{index}]"
        if expected_entry is None:
            rows.extend(
                _zone_entry_rows(
                    entry_path, None, actual_entry, forced=INTENT_ROW_ADDED, messages=messages
                )
            )
        elif actual_entry is None:
            rows.extend(
                _zone_entry_rows(
                    entry_path, expected_entry, None, forced=INTENT_ROW_MISSING, messages=messages
                )
            )
        else:
            rows.extend(
                _zone_entry_rows(entry_path, expected_entry, actual_entry, messages=messages)
            )
    return rows


def _zone_entry_rows(
    path: str,
    expected: object,
    actual: object,
    *,
    forced: str | None = None,
    messages: TesterMessages,
) -> list[CompareRow]:
    """Flatten one zone entry (or one non-mapping item)."""
    if not isinstance(expected, Mapping) and not isinstance(actual, Mapping):
        return [
            _intent_row(
                path, expected, actual, _normalize_generic, forced=forced, messages=messages
            )
        ]
    expected_map = expected if isinstance(expected, Mapping) else {}
    actual_map = actual if isinstance(actual, Mapping) else {}
    fields = _ordered_fields(
        expected_map, actual_map, _ZONE_FIELDS, include_empty=forced is None
    )
    return [
        _intent_row(
            f"{path}.{field}",
            expected_map.get(field),
            actual_map.get(field),
            _zone_field_normalizer(field),
            forced=forced,
            messages=messages,
        )
        for field in fields
    ]


def _zone_lists_equivalent(
    expected: Sequence[object], actual: Sequence[object]
) -> bool:
    """Return whether two target lists describe the same rates over the same hours.

    An entry's identity is its normalized rate plus the hours its period covers. Entries with the
    same rate are combined before comparison, so ``08:00-11:59 + 12:00-17:59`` and
    ``08:00-17:59`` are the same target. Entries otherwise (a different rate, a gap between the
    hours, an unparseable period) stay distinct.
    """
    return _canonical_zone_entries(expected) == _canonical_zone_entries(actual)


def _canonical_zone_entries(entries: Sequence[object]) -> tuple[object, ...]:
    """Return the order- and segmentation-insensitive identity of one target list."""
    hours_by_rate: dict[str, set[int]] = {}
    others: list[object] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            others.append(("other", _normalize_generic(entry)))
            continue
        rate = _normalize_rate(entry.get("Guaranteed throughput target"))
        hours = time_period_hours(entry.get("Effective time period"))
        if not hours:
            others.append(
                ("other", rate, _normalize_time(entry.get("Effective time period")))
            )
            continue
        hours_by_rate.setdefault(rate, set()).update(hours)
    canonical: list[object] = [
        ("rate", rate, run)
        for rate, hours in hours_by_rate.items()
        for run in _circular_hour_runs(hours)
    ]
    canonical.extend(others)
    return tuple(sorted(canonical, key=repr))


def _circular_hour_runs(hours: set[int]) -> list[tuple[int, int]]:
    """Split a set of hours of day into contiguous runs, allowing a run to cross midnight."""
    if not hours:
        return []
    if len(hours) >= 24:
        return [(0, 23)]
    ordered = sorted(hours)
    start_index = 0
    for index, hour in enumerate(ordered):
        following = ordered[(index + 1) % len(ordered)]
        if (hour + 1) % 24 != following:
            start_index = (index + 1) % len(ordered)
            break
    runs: list[tuple[int, int]] = []
    run_start = previous = ordered[start_index]
    for offset in range(1, len(ordered)):
        hour = ordered[(start_index + offset) % len(ordered)]
        if hour != (previous + 1) % 24:
            runs.append((run_start, previous))
            run_start = hour
        previous = hour
    runs.append((run_start, previous))
    return runs


def _scenario_list_rows(
    path: str,
    expected: object,
    actual: object,
    messages: TesterMessages,
) -> list[CompareRow]:
    """Flatten the site-level scenario array, including its nested per-site targets."""
    expected_entries = _sorted_entries(expected, _scenario_sort_key)
    actual_entries = _sorted_entries(actual, _scenario_sort_key)
    if not expected_entries and not actual_entries:
        return [
            _intent_row(
                path,
                expected if expected is not None else [],
                actual if actual is not None else [],
                _normalize_scenario_based,
                messages=messages,
            )
        ]
    rows: list[CompareRow] = []
    for index in range(max(len(expected_entries), len(actual_entries))):
        expected_entry = expected_entries[index] if index < len(expected_entries) else None
        actual_entry = actual_entries[index] if index < len(actual_entries) else None
        entry_path = f"{path}[{index}]"
        if expected_entry is None:
            rows.extend(
                _scenario_entry_rows(
                    entry_path, None, actual_entry, forced=INTENT_ROW_ADDED, messages=messages
                )
            )
        elif actual_entry is None:
            rows.extend(
                _scenario_entry_rows(
                    entry_path, expected_entry, None, forced=INTENT_ROW_MISSING, messages=messages
                )
            )
        else:
            rows.extend(
                _scenario_entry_rows(entry_path, expected_entry, actual_entry, messages=messages)
            )
    return rows


def _scenario_entry_rows(
    path: str,
    expected: object,
    actual: object,
    *,
    forced: str | None = None,
    messages: TesterMessages,
) -> list[CompareRow]:
    """Flatten one scenario entry (or one non-mapping item)."""
    if not isinstance(expected, Mapping) and not isinstance(actual, Mapping):
        return [
            _intent_row(
                path, expected, actual, _normalize_generic, forced=forced, messages=messages
            )
        ]
    expected_map = expected if isinstance(expected, Mapping) else {}
    actual_map = actual if isinstance(actual, Mapping) else {}
    fields = _ordered_fields(
        expected_map, actual_map, _SCENARIO_FIELDS, include_empty=forced is None
    )
    rows: list[CompareRow] = []
    for field in fields:
        expected_value = expected_map.get(field)
        actual_value = actual_map.get(field)
        if field == "Guaranteed throughput target by site":
            rows.extend(
                _zone_list_rows(f"{path}.{field}", expected_value, actual_value, messages)
            )
            continue
        rows.append(
            _intent_row(
                f"{path}.{field}",
                expected_value,
                actual_value,
                _scenario_field_normalizer(field),
                forced=forced,
                messages=messages,
            )
        )
    return rows


def _ordered_fields(
    expected: Mapping[str, object],
    actual: Mapping[str, object],
    preferred: tuple[str, ...],
    *,
    include_empty: bool,
) -> tuple[str, ...]:
    """Return the preferred fields first, then any extra field either side carries.

    ``include_empty`` keeps the schema's preferred leaf even when neither side carries it, so a
    matched entry always shows the full shape. An unmatched entry passes ``False``: listing fields
    neither side has would report a missing value that the entry never claimed.
    """
    keys = set(expected) | set(actual)
    ordered = tuple(field for field in preferred if include_empty or field in keys)
    extras = sorted(keys - set(preferred))
    return (*ordered, *extras)


def _sorted_entries(value: object, sort_key: Callable[[object], tuple[str, ...]]) -> list[object]:
    """Return the list entries sorted by their business identity."""
    if value is None:
        return []
    entries = list(value) if isinstance(value, list | tuple) else [value]
    return sorted(entries, key=sort_key)


def _zone_sort_key(entry: object) -> tuple[str, ...]:
    if not isinstance(entry, Mapping):
        return (repr(_normalize_generic(entry)),)
    return (
        repr(_normalize_time(entry.get("Effective time period"))),
        repr(_normalize_rate(entry.get("Guaranteed throughput target"))),
    )


def _scenario_sort_key(entry: object) -> tuple[str, ...]:
    if not isinstance(entry, Mapping):
        return (repr(_normalize_generic(entry)),)
    return (
        repr(_normalize_sites(entry.get("Site list"))),
        repr(_normalize_scenario_value(entry.get("Scenario"))),
        repr(_normalize_time(entry.get("Scenario period"))),
    )


def _zone_field_normalizer(field: str) -> Callable[[object], object]:
    if field == "Guaranteed throughput target":
        return _normalize_rate
    if field == "Effective time period":
        return _normalize_time
    return _normalize_generic


def _scenario_field_normalizer(field: str) -> Callable[[object], object]:
    if field == "Site list":
        return _normalize_sites
    if field == "Scenario":
        return _normalize_scenario_value
    if field == "Scenario period":
        return _normalize_time
    return _normalize_generic


def flatten_task_t(expected_text: str, actual_text: str) -> list[CompareRow]:
    """Return one comparison row per Task-T section, in template order.

    Both prompts are split on their ``## Heading`` sections so a difference is reported at
    ``task_t.Task Context`` instead of as two whole prompts. Only
    :data:`TASK_T_COMPARE_SECTIONS` is listed: the fixed terminology and expected-output prose is
    reference text, not a per-case value. ``status`` is the verbatim reading: two sections are equal
    when their text matches after whitespace and line breaks are collapsed. ``verdict`` is the
    semantic reading the pass/fail decision uses (notation and phrasing normalization), reported in
    its own column so the verbatim difference is never hidden. The fixed task-description prose is
    ``recorded``: shown, explained, and never part of the decision. A section carried by one side
    only is reported as missing or added.
    """
    expected = parse_sections(expected_text)
    actual = parse_sections(actual_text)
    template = set(TASK_T_SECTIONS)
    extra = sorted((set(expected) | set(actual)) - template)
    rows: list[CompareRow] = []
    for section in (*TASK_T_COMPARE_SECTIONS, *extra):
        path = f"task_t.{section}"
        if section not in actual:
            rows.append(
                CompareRow(
                    path,
                    expected.get(section, ""),
                    None,
                    INTENT_ROW_MISSING,
                    "section missing from the generated Task-T",
                    INTENT_ROW_MISSING,
                )
            )
            continue
        if section not in expected:
            rows.append(
                CompareRow(
                    path,
                    None,
                    actual[section],
                    INTENT_ROW_ADDED,
                    "section not in the expected Task-T",
                    INTENT_ROW_ADDED,
                )
            )
            continue
        expected_text_section = expected[section]
        actual_text_section = actual[section]
        status = (
            INTENT_ROW_SAME
            if _verbatim(expected_text_section) == _verbatim(actual_text_section)
            else INTENT_ROW_CHANGED
        )
        verdict, reason = _task_t_section_verdict(
            section, expected_text_section, actual_text_section
        )
        if status == INTENT_ROW_SAME and section not in RECORD_ONLY_TASK_T_SECTIONS:
            # The verbatim text already matches: no normalization note is needed.
            reason = ""
        rows.append(
            CompareRow(
                path,
                expected_text_section,
                actual_text_section,
                status,
                reason,
                verdict,
            )
        )
    return rows


def _verbatim(value: str) -> str:
    """Return the section text as written, with only whitespace and line breaks collapsed."""
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _verbatim_equal(expected: object, actual: object) -> bool:
    """Compare two intent values as written: only whitespace and line breaks are tolerated.

    Non-string values keep strict equality, so a normalized ``10`` vs ``"10"`` difference is still
    reported as a verbatim one.
    """
    if isinstance(expected, str) and isinstance(actual, str):
        return _verbatim(expected) == _verbatim(actual)
    return expected == actual


def _task_t_section_verdict(section: str, expected: str, actual: str) -> tuple[str, str]:
    """Return the semantic verdict and its explanation for one section both prompts carry."""
    if section in RECORD_ONLY_TASK_T_SECTIONS:
        if _verbatim(expected) == _verbatim(actual):
            return INTENT_ROW_SAME, "fixed template prose, not judged"
        return INTENT_ROW_RECORDED, "fixed template prose, record only"
    if section in NORMALIZED_TASK_T_SECTIONS:
        if _contexts_match(expected, actual):
            return INTENT_ROW_SAME, "semantically equal after normalization"
        return INTENT_ROW_CHANGED, "semantic text differs"
    if _normalize_section(section, expected) == _normalize_section(section, actual):
        return INTENT_ROW_SAME, "equal after normalization"
    return INTENT_ROW_CHANGED, ""


def compare_task_t(expected_text: str, actual_text: str) -> list[Diff]:
    """Compare the expected and actual Task-T prompts section by section."""
    return [
        Diff(
            path=row.path,
            expected=row.expected,
            actual="<missing>" if row.actual is None else row.actual,
            reason=row.reason,
        )
        for row in flatten_task_t(expected_text, actual_text)
        if row.verdict in (INTENT_ROW_CHANGED, INTENT_ROW_MISSING)
    ]


def time_period_hours(value: object) -> frozenset[int]:
    """Return the hours of day covered by one normalized time period.

    Accepts the hour-by-hour form the schema emits and a plain range such as ``00:00-06:00``;
    a value with no time pair yields an empty set so callers can fall back to another rule.
    """
    return frozenset(
        int(hour) for hour in _normalize_time(value) if hour.isdigit()
    )


def normalize_task_context(text: str) -> str:
    """Normalize the free-form Task Context for comparison.

    The SDK and the workbook describe the same context with different template labels
    (``Rate guarantee goal:``) and separators (``;`` vs a newline).  Stripping those labels from
    both sides keeps the comparison focused on the business values.
    """
    value = str(text or "")
    value = value.replace("：", ":").replace("，", ",").replace("；", ";")
    value = value.replace("–", "-").replace("—", "-").replace("~", "-").replace("→", "-")
    value = re.sub(r"\((?:full|whole) period\)", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\(recurring daily\)", "", value, flags=re.IGNORECASE)
    value = re.sub(
        r'start time\s*"?(\d{1,2}:\d{2})'
        + _OPTIONAL_SECONDS
        + r'"?\s*,\s*end time\s*"?(\d{1,2}:\d{2})'
        + _OPTIONAL_SECONDS
        + r'"?',
        r"\1-\2",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(
        r"(\d{1,2}:\d{2})"
        + _OPTIONAL_SECONDS
        + r"\s*(?:to|~|–|—|-)\s*(\d{1,2}:\d{2})"
        + _OPTIONAL_SECONDS,
        r"\1-\2",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\bensuring\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\bensure the .*? target is\s+", "", value, flags=re.IGNORECASE)
    # "with the objective to maximize X" and "maximize X" state the same requirement.
    value = re.sub(
        r"\b(?:with\s+)?(?:the\s+)?(?:objective|goal)\s+to\s+",
        "",
        value,
        flags=re.IGNORECASE,
    )
    # The same requirement may be rendered as a label ("objective: maximize X") or as a verb.
    # Do not match the tail of "Rate guarantee goal:" -- the label stripper below owns that.
    value = re.sub(r"\bobjective\s*:\s*", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\bcarrier frequency\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\bMbit/s\b", "Mbps", value, flags=re.IGNORECASE)
    value = re.sub(r"\bMbit\b", "Mbps", value, flags=re.IGNORECASE)
    value = _RATE_RE.sub(lambda match: f"{match.group(1)}Mbps", value)
    value = value.replace(";", "\n")
    value = re.sub(
        r"^\s*(?:time-segmented\s+)?(?:rate guarantee (?:goal|target)|"
        r"guaranteed throughput target|energy saving time(?: range)?|"
        r"cell rat for energy saving|cell radio access technology for energy saving|"
        r"energy saving mode|background event)\s*:\s*",
        "",
        value,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    value = re.sub(r"\bset the\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+to\s+", " ", value, flags=re.IGNORECASE)
    # A sentence-final period is punctuation, not meaning. It also ends a value written inside
    # braces/parens (``{00:00-22:00, ... 720p video.}``), so a following closing bracket must
    # count as a boundary too. A decimal point (``10.5Mbps``) is followed by a digit and survives.
    value = re.sub(r"\.(?=[\s}\)\]]|$)", "", value)
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"\s*([,:;])\s*", r"\1", value)
    return value.strip().lower()


#: Function words that carry no business value in a free-form Task Context.
_CONTEXT_STOPWORDS: Final[frozenset[str]] = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "at",
        "be",
        "during",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "the",
        "to",
        "with",
    }
)


def _task_context_tokens(text: str) -> tuple[str, ...]:
    """Return a word-order-insensitive token bag of the normalized Task Context."""
    # "Power Savings Ratio: 10" and "Set the Power Savings Ratio to 10" differ only in the label
    # separator, so a colon must not glue the label to its value in one form and not the other.
    tokens = re.findall(
        r"[a-z0-9][a-z0-9.+\-]*", normalize_task_context(text).replace(":", " ")
    )
    # A sentence-final period is never part of the business value: strip it here as well so the
    # token bag cannot report ``video.`` against ``video`` when the normalizer missed that spot.
    # Only trailing dots are removed, keeping decimals (``10.5mbps``) and hyphenated values.
    stripped = (token.rstrip(".") for token in tokens)
    return tuple(sorted(token for token in stripped if token and token not in _CONTEXT_STOPWORDS))


_RATE_MBPS_RE: Final[re.Pattern[str]] = re.compile(r"(\d+(?:\.\d+)?)\s*mbps", re.IGNORECASE)
_SITE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:lnr|nes|nres|lte)_[a-z0-9_]+\b", re.IGNORECASE
)
_RAT_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:e-utran|eutran|lte|4g|ng-ran|ngran|nr|5g|lnr)\b", re.IGNORECASE
)
_MODE_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:aggressive|conservative|lossless|lossy)\b|"
    r"\buser experience first\b|\benergy saving first\b",
    re.IGNORECASE,
)
_RAT_MAP: Final[dict[str, str]] = {
    "e-utran": "LTE",
    "eutran": "LTE",
    "lte": "LTE",
    "4g": "LTE",
    "ng-ran": "NR",
    "ngran": "NR",
    "nr": "NR",
    "5g": "NR",
    "lnr": "ALL",
}


@dataclass(frozen=True)
class _ContextSignature:
    """Business signals extracted from one free-form Task Context."""

    rates: frozenset[str]
    hours: frozenset[int]
    sites: frozenset[str]
    rats: frozenset[str]
    modes: frozenset[str]
    tokens: frozenset[str]


def _context_signature(text: str) -> _ContextSignature:
    """Extract rates, hours, sites, RATs and modes from one Task Context."""
    normalized = normalize_task_context(text)
    raw = str(text or "").lower()
    rates = frozenset(_RATE_MBPS_RE.findall(normalized))
    hours = frozenset(int(hour) for hour in _normalize_time(normalized) if hour.isdigit())
    sites = frozenset(match.lower() for match in _SITE_RE.findall(raw))
    rats = frozenset(_RAT_MAP[match.lower()] for match in _RAT_RE.findall(raw))
    modes = frozenset(_normalize_mode(match) for match in _MODE_RE.findall(raw))
    tokens = frozenset(_task_context_tokens(text))
    return _ContextSignature(rates, hours, sites, rats, modes, tokens)


def _contexts_match(expected: str, actual: str) -> bool:
    """Compare two Task Contexts by business signals, falling back to a token bag.

    A context that carries rates, sites, RATs or modes is compared on those signals only; the
    phrasing then differs freely. A context that only carries a time range is additionally compared
    on its token bag, so a changed video bitrate or another value is still caught.
    """
    exp = _context_signature(expected)
    act = _context_signature(actual)
    business = any(
        (
            exp.rates,
            exp.sites,
            exp.rats,
            exp.modes,
            act.rates,
            act.sites,
            act.rats,
            act.modes,
        )
    )
    if business:
        return (
            exp.rates == act.rates
            and exp.hours == act.hours
            and exp.sites == act.sites
            and exp.rats == act.rats
            and exp.modes == act.modes
        )
    return exp.hours == act.hours and exp.tokens == act.tokens


def _normalize_section(section: str, value: str) -> str:
    text = _clean_text(value)
    if section == "Task Object":
        text = re.sub(r"^(?:the area is|area|region)\s*:?\s*", "", text, flags=re.IGNORECASE)
        text = text.rstrip(".")
        # The packaged template's example writes ``Area: "Region A"``; the quotes are the
        # example's formatting, not part of the area name, so they are not a business difference.
        if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
            text = text[1:-1].strip()
    elif section == "Task Target":
        text = re.sub(
            r"^(?:energy consumption goal|goal|target)\s*:\s*", "", text, flags=re.IGNORECASE
        )
        # The section is a single goal phrase; its label casing is not a business difference.
        text = text.lower()
    return text


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _normalize_intent_value(key: str, value: object) -> object:
    if key == "Operation type":
        return _clean_text(str(value or "")).capitalize()
    if key == "Energy saving cell RAT":
        return _normalize_rat(value)
    if key == "Energy saving aggressiveness":
        return _normalize_mode(value)
    if key == "Energy saving region":
        return _clean_text(str(value or "")).lower()
    if key == "Whether Experience-Preserving Energy Saving is Required":
        return _normalize_experience(value)
    if key == "Special Requirements for Carrier Shutdown Frequencies":
        return _clean_text(str(value or "")).lower()
    if key == "Energy saving time":
        return _normalize_time(value)
    if key == "Frequencies of carriers that can be shut down":
        return _normalize_frequencies(value)
    if key == "Gain target":
        return _normalize_gain(value)
    if key == "Guaranteed throughput target by zone":
        return _normalize_zone_targets(value)
    if key == "Scenario-based energy saving":
        return _normalize_scenario_based(value)
    return _normalize_generic(value)


def _normalize_rat(value: object) -> str:
    text = _clean_text(str(value or "")).upper()
    return _RAT_ALIASES.get(text, text)


def _normalize_mode(value: object) -> str:
    text = " ".join(_clean_text(str(value or "")).lower().replace("-", " ").split())
    if not text:
        return ""
    if (
        "aggressive" in text
        or "maximize energy" in text
        or "high gs" in text
        or text == "green"
    ):
        return "Aggressive"
    if (
        "conservative" in text
        or "maximize user" in text
        or "maximize kpi" in text
        or "kpi assurance" in text
    ):
        return "Conservative"
    return text


def _normalize_experience(value: object) -> str:
    text = _clean_text(str(value or "")).lower()
    if not text:
        return ""
    if text in {"y", "yes", "true"} or "experience first" in text or "lossless" in text:
        return "Y"
    if text in {"n", "no", "false"} or "energy saving first" in text or "lossy" in text:
        return "N"
    return text.upper()


def _normalize_gain(value: object) -> str:
    text = _clean_text(str(value or ""))
    if not text:
        return ""
    match = _NUMBER_RE.search(text)
    return match.group(1) if match is not None else text.lower()


def _normalize_frequencies(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        return (_clean_text(str(value or "")),)
    normalized: list[str] = []
    for item in value:
        text = _clean_text(str(item or "")).replace(",", "")
        match = _NUMBER_RE.search(text)
        normalized.append(match.group(1) if match is not None else text.lower())
    return tuple(sorted(set(normalized)))


def _normalize_time(value: object) -> tuple[str, ...]:
    text = _clean_text(str(value or ""))
    if not text:
        return ()
    hours: set[int] = set()
    for match in _TIME_PAIR_RE.finditer(text):
        start = int(match.group(1))
        end = int(match.group(3))
        end_minute = int(match.group(4))
        if end < start:
            end += 24
        # ``08:00-09:59`` covers hour 9; ``19:00-22:00`` stops before hour 22. Ignoring the end
        # minute made the range form lose its last hour, so it never matched the expanded
        # ``08:00-08:59&09:00-09:59`` form the SDK emits.
        last = end if end_minute > 0 else end - 1
        for hour in range(start, min(last, 23) + 1):
            hours.add(hour % 24)
    if not hours:
        return (text.lower(),)
    return tuple(str(hour) for hour in sorted(hours))


def _normalize_zone_targets(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        return (_normalize_generic(value),)
    entries: list[tuple[object, ...]] = []
    for item in value:
        if not isinstance(item, Mapping):
            entries.append((_normalize_generic(item),))
            continue
        rate = _normalize_rate(item.get("Guaranteed throughput target"))
        period = _normalize_time(item.get("Effective time period"))
        entries.append((rate, period))
    return tuple(sorted(entries, key=repr))


def _normalize_scenario_based(value: object) -> tuple[object, ...]:
    if value is None:
        return ()
    if not isinstance(value, list | tuple):
        return (_normalize_generic(value),)
    entries: list[tuple[object, ...]] = []
    for item in value:
        if not isinstance(item, Mapping):
            entries.append((_normalize_generic(item),))
            continue
        sites = _normalize_sites(item.get("Site list"))
        targets = _normalize_zone_targets(item.get("Guaranteed throughput target by site"))
        scenario = _normalize_scenario_value(item.get("Scenario"))
        period = _normalize_time(item.get("Scenario period"))
        entries.append((sites, targets, scenario, period))
    return tuple(sorted(entries, key=repr))


def _normalize_scenario_value(value: object) -> str:
    text = _clean_text(str(value or "")).lower()
    if text in {"outage", "power cut", "power outage"}:
        # "Outage" and "power outage" name the same background event.
        return "power outage"
    return text


def _normalize_sites(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        return (_clean_text(str(value or "")),) if value else ()
    sites: list[str] = []
    for item in value:
        text = _clean_text(str(item or ""))
        lowered = text.lower()
        for prefix in _SITE_PREFIXES:
            if lowered.startswith(prefix):
                text = text[len(prefix) :].strip()
                break
        if text:
            sites.append(text)
    return tuple(sorted(set(sites)))


def _normalize_rate(value: object) -> str:
    text = _clean_text(str(value or ""))
    match = _RATE_RE.search(text)
    if match is not None:
        return match.group(1)
    number = _NUMBER_RE.search(text)
    return number.group(1) if number is not None else text.lower()


def _normalize_generic(value: object) -> object:
    if value is None:
        return ""
    if isinstance(value, Mapping):
        return tuple(sorted((str(key), _normalize_generic(item)) for key, item in value.items()))
    if isinstance(value, list | tuple):
        return tuple(_normalize_generic(item) for item in value)
    if isinstance(value, str):
        return _clean_text(value).lower()
    return value
