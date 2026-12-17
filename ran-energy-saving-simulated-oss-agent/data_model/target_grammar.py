"""The sample's one grammar for a time-segmented guaranteed-throughput target.

Before this module the sample carried seven copies of the same regex in three dialects
(``client_flow``, ``client_policy``, ``grounding``, ``pre_task_negotiation``, ``pure_a2a``
and the Task-T pre-check). A live run then sent ``{08:00-18:00: 10Mbps}`` — the form
the English slot overlay asks the model to write — while the accept path accepted only
``{08:00~18:00,10Mbps}`` and dropped the negotiated value without a trace.

Every module parses targets through this module now. It reads the notations the repository and the
vendor actually produce (tilde, hyphen, en/em dash, ``to``, Chinese punctuation, one- or two-digit
hours, optional braces) and writes the canonical ``{HH:MM-HH:MM,NMbps}`` form back.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

__all__ = [
    "TargetSegment",
    "canonical_target",
    "find_segments",
    "find_windows",
    "format_segments",
    "format_segments_for_language",
    "has_overlap",
    "has_segment",
    "normalize_text",
    "parse_rates",
]

#: The unit spellings of one throughput rate. The operator corpus, the vendor and the decision
#: model each write a different one; they name the same rate, and the canonical form is ``Mbps``.
#: The lookahead only stops a longer Latin word (``Mbitrate``) from matching; it deliberately
#: accepts a CJK character immediately after the unit, without separating whitespace.
_RATE_UNIT: Final[str] = r"(?:Mbps|Mbit/s|Mbit)(?![A-Za-z])"

#: One window followed by its rate. Prose such as ``08:00 to 18:00`` without a rate never matches,
#: and a rate followed by a window (``10Mbps during 08:00-18:00``) never matches either.
_SEGMENT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\{?\s*"
    r"(?P<start>\d{1,2}:\d{2})\s*"
    r"(?:~|～|-|–|—|至|到|\bto\b)\s*"
    r"(?P<end>\d{1,2}:\d{2})\s*"
    r"[,:：，、]\s*"
    r"(?P<rate>\d+(?:\.\d+)?)\s*"
    + _RATE_UNIT
    + r"\s*\}?",
    re.IGNORECASE,
)

#: One plain rate outside a target segment, e.g. "reduce the target from 10Mbps to 2Mbps".
_RATE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?P<rate>\d+(?:\.\d+)?)\s*" + _RATE_UNIT,
    re.IGNORECASE,
)


#: One clock window without a rate, e.g. the outage window of a background event.
_WINDOW_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?P<start>\d{1,2}:\d{2})\s*"
    r"(?:~|～|-|–|—|至|到|\bto\b)\s*"
    r"(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class TargetSegment:
    """One parsed ``{HH:MM-HH:MM,NMbps}`` segment.

    Attributes:
        start: canonical start clock, ``HH:MM``.
        end: canonical end clock, ``HH:MM``.
        rate_mbps: numeric guaranteed rate in Mbps.
        raw: the matched source text, kept for logs and trace.
    """

    start: str
    end: str
    rate_mbps: float
    raw: str

    @property
    def start_minutes(self) -> int:
        """Return the start clock as minutes from midnight."""
        return _minutes(self.start)

    @property
    def end_minutes(self) -> int:
        """Return the end clock as minutes from midnight."""
        return _minutes(self.end)

    def canonical(self) -> str:
        """Return this segment in the canonical ``{HH:MM-HH:MM,NMbps}`` form."""
        return f"{{{self.start}-{self.end},{self.rate_mbps:g}Mbps}}"


def find_segments(text: object) -> list[TargetSegment]:
    """Return every valid target segment of one text, in source order.

    Args:
        text: any value a caller may hold; non-strings yield no segments.

    Returns:
        The parsed segments; out-of-range clocks are skipped rather than guessed.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    segments: list[TargetSegment] = []
    for match in _SEGMENT_PATTERN.finditer(text):
        start = _canonical_clock(match.group("start"))
        end = _canonical_clock(match.group("end"))
        if start is None or end is None:
            continue
        segments.append(TargetSegment(start, end, float(match.group("rate")), match.group(0)))
    return segments


def parse_rates(text: object) -> list[float]:
    """Return the numeric throughput rates stated in one text, in source order.

    Args:
        text: any value a caller may hold; non-strings yield no rates.

    Returns:
        The rates in Mbps; every unit spelling of :data:`_RATE_UNIT` parses the same.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    return [float(match.group("rate")) for match in _RATE_PATTERN.finditer(text)]


def format_segments(segments: list[TargetSegment]) -> str:
    """Render segments in the canonical joined form used by Task-T and the accept text."""
    return ", ".join(segment.canonical() for segment in segments)


def format_segments_for_language(segments: Iterable[TargetSegment], language: str) -> str:
    """Render segments with the separator of ``language`` (Chinese uses the ideographic comma)."""
    separator = "、" if language.startswith("zh") else ", "
    return separator.join(segment.canonical() for segment in segments)


def canonical_target(text: object, language: str) -> str:
    """Return the canonical form of the target segments in ``text``, or ``""``."""
    segments = find_segments(text)
    return format_segments_for_language(segments, language) if segments else ""


#: Two segments written back to back (``{...}{...}``) with no separator between them.
_ADJACENT_SEGMENTS: Final[re.Pattern[str]] = re.compile(r"\}\s*\{")


def join_adjacent_segments(text: str) -> str:
    """Separate back-to-back target segments with the comma the canonical form uses.

    A display-only repair: a live model recorded ``{08:00-10:00,10Mbps}{day2,15:00-18:00,10Mbps}``
    as one structured value. Every value and qualifier (``day2``) is kept exactly as recorded; only
    the missing separator is inserted. The text sent to the vendor is built from the decision, not
    from this repaired copy.
    """
    return _ADJACENT_SEGMENTS.sub("},{", text)


def has_overlap(segments: Sequence[TargetSegment]) -> bool:
    """Return whether any two target segments overlap."""
    intervals = sorted((segment.start_minutes, segment.end_minutes) for segment in segments)
    for index in range(1, len(intervals)):
        if intervals[index][0] < intervals[index - 1][1]:
            return True
    return False


def normalize_text(text: object) -> str | None:
    """Return the canonical target of one text, or ``None`` when it carries none."""
    segments = find_segments(text)
    if not segments:
        return None
    return format_segments(segments)


def has_segment(text: object) -> bool:
    """Return whether one text carries at least one valid target segment."""
    return bool(find_segments(text))


def find_windows(text: object) -> tuple[tuple[str, str], ...]:
    """Return every ``(start, end)`` clock window of one text, in written order.

    A segmented event names more than one window ("power outage from 08:00 to 10:00 and 15:00 to
    18:00"). Reading only the first would leave the second segment at the rate the server just
    rejected, so every window is returned.
    """
    if not isinstance(text, str) or not text.strip():
        return ()
    windows: list[tuple[str, str]] = []
    for match in _WINDOW_PATTERN.finditer(text):
        start = _canonical_clock(match.group("start"))
        end = _canonical_clock(match.group("end"))
        if start is None or end is None:
            continue
        windows.append((start, end))
    return tuple(windows)


def _canonical_clock(value: str) -> str | None:
    """Return ``HH:MM`` for a valid clock, ``None`` when the clock is out of range.

    ``24:00`` is a legal clock in this sample: time windows are half-open one-day intervals whose
    end is ``24:00`` (see the slot constraint), so it is not an out-of-range hour.
    """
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


def _minutes(clock: str) -> int:
    """Convert one canonical ``HH:MM`` clock to minutes from midnight."""
    hours_text, _, minutes_text = clock.partition(":")
    return int(hours_text) * 60 + int(minutes_text)
