"""Log-filter checks of the Web UI server entrypoint (no sockets)."""

from __future__ import annotations

import logging

from console.serve import _TesterPollingAccessFilter, _build_parser


def test_the_ui_parser_defaults_to_confirm_mode() -> None:
    """A hand-started UI uses the same presentation default as the launcher."""
    args = _build_parser().parse_args(
        ["--env-file", ".env", "--port", "8080", "--transport", "webhook"]
    )

    assert args.mode == "confirm"


def _access_record(method: str, path: str) -> logging.LogRecord:
    """Build one uvicorn access record with the arguments its formatter expects."""
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        path,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:60244", method, path, "1.1", 200),
        None,
    )


def test_tester_batch_poll_is_not_logged() -> None:
    """The tester polls its batch once a second; that line must not bury the launcher log."""
    assert (
        _TesterPollingAccessFilter().filter(
            _access_record("GET", "/api/tester/batches/batch-1")
        )
        is False
    )


def test_tester_batch_commands_stay_in_the_access_log() -> None:
    """Only the read poll is noise: starting or cancelling a batch is worth keeping."""
    filter_ = _TesterPollingAccessFilter()
    assert filter_.filter(_access_record("POST", "/api/tester/batches/batch-1/start")) is True
    assert filter_.filter(_access_record("GET", "/api/tester/batches")) is True


def test_other_access_logs_are_kept() -> None:
    """The filter is scoped to the tester batch poll, not to the whole UI."""
    assert _TesterPollingAccessFilter().filter(_access_record("GET", "/api/runs/run-1")) is True
