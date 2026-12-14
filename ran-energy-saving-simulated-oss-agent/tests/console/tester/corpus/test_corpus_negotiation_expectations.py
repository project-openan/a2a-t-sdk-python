"""Contract tests of the recorded negotiation replies of the live cases."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

CASES_DIR = Path(__file__).resolve().parents[4] / "console" / "tester" / "corpus" / "cases"


def _case(case_id: int) -> dict[str, Any]:
    for path in CASES_DIR.glob(f"{case_id}-*.yaml"):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("id") == case_id:
            return document
    raise AssertionError(f"case {case_id} not found")


def _a2at_rounds(case_id: int) -> list[str]:
    rounds = _case(case_id)["expect"]["protocols"]["a2a-t"]["negotiation"]["rounds"]
    return [str(round_text) for round_text in rounds]


def test_case_29_does_not_expect_a_rate_the_request_never_states() -> None:
    """The request states 15Mbps; 'from 10' fails even a correct accept of 2Mbps."""
    rounds = _a2at_rounds(29)

    assert rounds
    assert "from 10" not in rounds[0]
    assert "2 Mbps" in rounds[0]


def test_case_30_does_not_expect_a_rate_the_request_never_states() -> None:
    rounds = _a2at_rounds(30)

    assert rounds
    assert "from 10" not in rounds[0]
    assert "2Mbps" in rounds[0]
