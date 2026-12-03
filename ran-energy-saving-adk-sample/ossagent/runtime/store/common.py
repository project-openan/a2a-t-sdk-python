"""Small value helpers shared by the client store records and SQLite implementation."""

from __future__ import annotations

import ctypes
import json
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final

#: Longest user request/title shown in list responses.
SUMMARY_LIMIT: Final[int] = 200
def now_iso() -> str:
    """Return the current UTC time in ISO 8601 form."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pid_alive(pid: int) -> bool:
    """Return whether one process is still running (used to sweep stale client runs)."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        process_handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # type: ignore[attr-defined]
        if not process_handle:
            return False
        ctypes.windll.kernel32.CloseHandle(process_handle)  # type: ignore[attr-defined]
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _truncate(value: str, limit: int = SUMMARY_LIMIT) -> str:
    """Truncate one display string."""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _dump_json(value: Mapping[str, object] | None) -> str:
    """Serialize one JSON object deterministically."""
    return json.dumps(dict(value or {}), ensure_ascii=False, sort_keys=True)


def _load_json(value: object) -> dict[str, object]:
    """Parse one JSON object column, returning an empty object for malformed values."""
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}

