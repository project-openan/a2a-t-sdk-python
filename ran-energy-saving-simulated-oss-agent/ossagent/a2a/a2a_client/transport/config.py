"""Resolved connection settings of the vendor EMS."""

from __future__ import annotations

from dataclasses import dataclass, field

from infra.config import (
    DEFAULT_EMS_IDLE_TIMEOUT_SECONDS,
    DEFAULT_EMS_POLL_AFTER_SECONDS,
    DEFAULT_EMS_POLL_INTERVAL_SECONDS,
    DEFAULT_EMS_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_EMS_SEND_TIMEOUT_SECONDS,
    SampleConfig,
)

from ossagent.a2a.a2a_client.transport.errors import EmsConfigError


@dataclass(frozen=True)
class EmsConfig:
    """Resolved vendor EMS connection settings.

    Attributes:
        a2a_base: Full A2A surface URL (``.../a2a/json``).
        token_url: Session endpoint.
        token_user: Northbound user name.
        token_value: Password; excluded from ``repr``.
        verify_tls: Whether TLS certificates are verified.
        idle_timeout: Seconds without a ``data:`` frame before switching to polling.
        request_timeout: Per-request budget.
        poll_interval: Seconds between task polls.
        poll_after_silence: Silence before a non-terminal Task is handed to background tracking.
        defer_to_tracker: Whether the process owns a background tracker for the Task.
        token_refresh_skew: Refresh the token this many seconds before it expires.
        wire_log: Whether the raw exchange is written to ``wire.jsonl``.
    """

    a2a_base: str
    token_url: str
    token_user: str
    token_value: str = field(repr=False)
    verify_tls: bool = False
    idle_timeout: float = DEFAULT_EMS_IDLE_TIMEOUT_SECONDS
    read_after_send: bool = True
    request_timeout: float = DEFAULT_EMS_REQUEST_TIMEOUT_SECONDS
    send_timeout: float = DEFAULT_EMS_SEND_TIMEOUT_SECONDS
    poll_interval: float = DEFAULT_EMS_POLL_INTERVAL_SECONDS
    poll_after_silence: float = DEFAULT_EMS_POLL_AFTER_SECONDS
    defer_to_tracker: bool = False
    token_refresh_skew: float = 60.0
    wire_log: bool = True

    @classmethod
    def from_config(cls, config: SampleConfig) -> EmsConfig:
        """Build the settings from one sample configuration.

        Raises:
            EmsConfigError: when one of the four required values is empty.
        """
        missing = [
            name
            for name, value in (
                ("A2AT_SAMPLE_EMS_A2A_BASE", config.ems_a2a_base),
                ("A2AT_SAMPLE_EMS_TOKEN_URL", config.ems_token_url),
                ("A2AT_SAMPLE_EMS_TOKEN_USER", config.ems_token_user),
                ("A2AT_SAMPLE_EMS_TOKEN_VALUE", config.ems_token_value),
            )
            if not value.strip()
        ]
        if missing:
            raise EmsConfigError(f"EMS configuration is missing {', '.join(missing)}")
        return cls(
            a2a_base=config.ems_a2a_base.rstrip("/"),
            token_url=config.ems_token_url,
            token_user=config.ems_token_user,
            token_value=config.ems_token_value,
            verify_tls=config.ems_verify_tls,
            idle_timeout=config.ems_idle_timeout,
            read_after_send=config.ems_read_after_send,
            request_timeout=config.ems_request_timeout,
            send_timeout=config.ems_send_timeout,
            poll_interval=config.ems_poll_interval,
            poll_after_silence=config.ems_poll_after_silence,
            defer_to_tracker=config.defer_to_tracker,
            wire_log=config.ems_wire_log,
        )

