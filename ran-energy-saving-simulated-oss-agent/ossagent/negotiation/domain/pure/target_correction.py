"""Deterministic correction of an overlapping time-segmented pure-A2A target.

The decision model owns an overlap correction in the normal path. When it still rejects a target
correction question that has a derivable answer, the pure reject guard asks it once to correct the
decision and then falls back to this module. The split rule follows the corpus expectation: keep
the earlier-starting window and start the overlapping window at the earlier window's end, so the
overlap keeps the first-stated rate. The planner only handles a simple two-window partial overlap;
anything else returns ``None`` so the caller leaves the decision to the model or a refusal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

#: One ``rate`` with its stated window ("10 Mbit/s from 08:00 to 12:00").
_RATE_WINDOW: Final[re.Pattern[str]] = re.compile(
    r"(?P<rate>\d+(?:\.\d+)?)\s*(?:Mbps|Mbit/s|Mbit)\b"
    r"[^0-9]{0,24}?(?:from\s+)?(?P<start>\d{1,2}:\d{2})\s*"
    r"(?:~|～|-|–|—|至|到|\bto\b|until)\s*(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TargetCorrection:
    """One concrete non-overlapping target answer derived from the request.

    Attributes:
        text: The message to send to the vendor.
        rationale: Why the client chose this corrected target, for the trace and the log.
    """

    text: str
    rationale: str


def plan_overlap_correction(request_text: str) -> TargetCorrection | None:
    """Return a non-overlapping target derived from an overlapping two-window request.

    ``None`` means the request does not state exactly two partially overlapping rate windows, so
    no deterministic correction is derivable.
    """
    if not isinstance(request_text, str) or not request_text.strip():
        return None
    segments: list[tuple[int, int, float]] = []
    for match in _RATE_WINDOW.finditer(request_text):
        start = _clock(match.group("start"))
        end = _clock(match.group("end"))
        if start is None or end is None:
            continue
        start_minutes = _minutes(start)
        end_minutes = _minutes(end)
        if end_minutes <= start_minutes:
            continue
        segments.append((start_minutes, end_minutes, float(match.group("rate"))))
    if len(segments) != 2:
        return None
    first, second = sorted(segments, key=lambda segment: segment[0])
    first_start, first_end, first_rate = first
    second_start, second_end, second_rate = second
    if not (first_start < second_start < first_end < second_end):
        return None
    split = _format(first_end)
    text = (
        "Set the guaranteed throughput targets: "
        f"{_format(first_start)}-{_format(first_end)}→{first_rate:g}Mbps,"
        f"{split}-{_format(second_end)}→{second_rate:g}Mbps."
    )
    return TargetCorrection(
        text=text,
        rationale=(
            f"the request's target windows overlap; split at {split} keeping the stated rates "
            f"{first_rate:g}Mbps and {second_rate:g}Mbps"
        ),
    )


def _minutes(clock: str) -> int:
    hours, minutes = clock.split(":", 1)
    return int(hours) * 60 + int(minutes)


def _format(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _clock(value: str) -> str | None:
    hours_text, _, minutes_text = value.partition(":")
    hours = int(hours_text)
    minutes = int(minutes_text)
    if not 0 <= minutes <= 59:
        return None
    if hours == 24 and minutes == 0:
        return "24:00"
    if not 0 <= hours <= 23:
        return None
    return f"{hours:02d}:{minutes:02d}"


__all__ = ["TargetCorrection", "plan_overlap_correction"]
