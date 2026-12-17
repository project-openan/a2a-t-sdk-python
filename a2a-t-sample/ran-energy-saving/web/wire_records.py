"""Read the redacted wire logs of one run.

``wire.jsonl`` holds the engineer-client hop; a legacy forwarding process wrote its own
``wire-oss.jsonl`` so two processes never append to one file. Both are merged here in event order
for runs recorded under that topology. The records are already redacted by the writer, so no second
scrub is applied.
"""

from __future__ import annotations

import json
from pathlib import Path


def read_wire_records(
    runs_dir: Path, run_id: str, *, include_errors: bool = False
) -> list[dict[str, object]]:
    """Return every redacted wire record of one run, in event order.

    The inspector must show the complete raw exchange: an early ``message:send`` is exactly what a
    long polling run is investigated for, so no head or tail record may be dropped.

    Args:
        runs_dir: Directory holding the per-run subdirectories.
        run_id: Run whose wire logs are read.
        include_errors: Also merge ``wire-error.jsonl``. A frame the SDK or the raw reader
            rejected never reaches ``wire.jsonl``, so a troubleshooting view needs it; the
            presentation keeps its historical two-file view by default.
    """
    records: list[dict[str, object]] = []
    for name in ("wire.jsonl", "wire-oss.jsonl"):
        records.extend(_read_wire_file(Path(runs_dir) / run_id / name))
    if include_errors:
        records.extend(_read_wire_file(Path(runs_dir) / run_id / "wire-error.jsonl"))
    records.sort(key=lambda record: str(record.get("ts") or ""))
    return records


def _read_wire_file(path: Path) -> list[dict[str, object]]:
    """Read one wire log file, skipping malformed lines."""
    if not path.is_file():
        return []
    records: list[dict[str, object]] = []
    try:
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    records.append(record)
    except OSError:
        return []
    return records


__all__ = ["read_wire_records"]
