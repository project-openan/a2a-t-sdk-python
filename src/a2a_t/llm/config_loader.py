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

"""Load LLM client configuration from .env files and OS environment variables."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from a2a_t.config.errors import ConfigFileNotFoundError
from a2a_t.config.source import default_env_path as _config_default_env_path
from a2a_t.config.source import load_config_values
from a2a_t.llm.errors import LLMConfigError
from a2a_t.llm.models import LLMClientConfig

_MAX_HISTORY_WINDOW = 100
_MAX_SESSION_MAX_TOTAL = 3000
_MAX_SESSION_MAX_PER_PROVIDER = 1000
_MAX_TIMEOUT_RETRIES = 5

#: Accepted reasoning-effort values (Java ``LLMClientConfig.VALID_REASONING_EFFORTS``).
_VALID_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")
#: Accepted ``A2AT_LLM_RESPONSE_FORMAT`` values.
_VALID_RESPONSE_FORMATS = ("json_object", "json_schema")
#: Default completion cap of a structured call when ``A2AT_LLM_MAX_TOKENS`` is not configured.
#: A structured call must emit a whole JSON object, and a reasoning model spends part of the
#: completion budget on its thinking; 16384 leaves room for both while still bounding a runaway
#: generation. ``A2AT_LLM_MAX_TOKENS=none`` removes the cap explicitly.
DEFAULT_MAX_TOKENS = 16384


def default_env_path() -> Path:
    """Return the default .env path used by LLM integrations."""
    return _config_default_env_path()


def coerce_reasoning_effort(value: str | None) -> str | None:
    """Parse and validate the optional reasoning-effort configuration value.

    A blank value stays unset. A non-blank value is trimmed and normalized to lower case and must
    name one of the accepted reasoning efforts, mirroring the Java ``validateReasoningEffort``
    check (``LLMConfigError`` on any other value).

    Args:
        value: raw configuration value, may be ``None``.

    Returns:
        the normalized reasoning effort, or ``None`` when unset.

    Raises:
        LLMConfigError: when the value is not one of the accepted reasoning efforts.
    """
    if value is None or not value.strip():
        return None
    normalized = value.strip().lower()
    if normalized not in _VALID_REASONING_EFFORTS:
        raise LLMConfigError(f"Invalid reasoningEffort value '{normalized}'. Valid values: {_VALID_REASONING_EFFORTS}")
    return normalized


def coerce_optional_int(value: str | None, key: str) -> int | None:
    """Parse an optional integer environment value."""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise LLMConfigError(f"{key} must be an integer") from exc


def coerce_max_tokens(value: str | None) -> int | None:
    """Parse ``A2AT_LLM_MAX_TOKENS`` into a completion cap."""
    if value is None or not value.strip():
        return DEFAULT_MAX_TOKENS
    normalized = value.strip().lower()
    if normalized in {"none", "null"}:
        return None
    try:
        parsed = int(normalized)
    except ValueError as exc:
        raise LLMConfigError("A2AT_LLM_MAX_TOKENS must be an integer, 'none' or 'null'") from exc
    if parsed <= 0:
        raise LLMConfigError("A2AT_LLM_MAX_TOKENS must be greater than zero, or 'none'/'null'")
    return parsed


def coerce_optional_float(
    value: str | None, key: str, *, minimum: float | None = None, exclusive_minimum: bool = False
) -> float | None:
    """Parse an optional float environment value.

    Blank means "not set" (``None``: the provider default applies). A set value must be a finite
    number; with ``minimum`` it must also be at least (or, with ``exclusive_minimum``, above) it.
    """
    if value is None or not value.strip():
        return None
    try:
        parsed = float(value)
    except ValueError as exc:
        raise LLMConfigError(f"{key} must be a float") from exc
    if not math.isfinite(parsed):
        raise LLMConfigError(f"{key} must be a finite number")
    if minimum is not None and (parsed <= minimum if exclusive_minimum else parsed < minimum):
        bound = "greater than" if exclusive_minimum else "at least"
        raise LLMConfigError(f"{key} must be {bound} {minimum:g}")
    return parsed


def coerce_boolean(value: str | None, key: str, *, default: bool) -> bool:
    """Parse a boolean environment value.

    A blank value keeps the default. A non-blank value must be ``true`` or ``false`` (case
    insensitive), mirroring the Java ``parseBoolean`` check.
    """
    if value is None or not value.strip():
        return default
    normalized = value.strip().lower()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise LLMConfigError(f"{key} must be a boolean value (true/false)")


def coerce_timeout_retries(value: str | None, key: str) -> int:
    """Parse and bound the optional number of retries after a transport timeout."""
    parsed = coerce_optional_int(value, key)
    if parsed is None:
        return 0
    if parsed < 0 or parsed > _MAX_TIMEOUT_RETRIES:
        raise LLMConfigError(f"{key} must be between 0 and {_MAX_TIMEOUT_RETRIES}")
    return parsed


def coerce_response_format(value: str | None, key: str) -> str:
    """Parse the structured-call response format; a blank value keeps ``json_schema``."""
    if value is None or not value.strip():
        return "json_schema"
    normalized = value.strip().lower()
    if normalized not in _VALID_RESPONSE_FORMATS:
        raise LLMConfigError(f"{key} must be one of {_VALID_RESPONSE_FORMATS}")
    return normalized


def coerce_extra_body(value: str | None, key: str) -> dict[str, Any] | None:
    """Parse the optional provider-specific ``extra_body`` JSON object."""
    if value is None or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise LLMConfigError(f"{key} must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise LLMConfigError(f"{key} must be a JSON object")
    return parsed


def coerce_bounded_int(value: int | str, key: str, *, max_value: int) -> int:
    """Parse an integer config value and enforce a positive upper bound."""
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise LLMConfigError(f"{key} must be an integer") from exc
    if parsed <= 0:
        raise LLMConfigError(f"{key} must be greater than zero")
    if parsed > max_value:
        raise LLMConfigError(f"{key} must be less than or equal to {max_value}")
    return parsed


class LLMConfigLoader:
    """Load and validate default LLM settings from unified SDK configuration."""

    @classmethod
    def load(cls, env_path: Path | None = None, *, default_path: Path | None = None) -> LLMClientConfig:
        """Load LLM settings, with .env keys taking precedence over OS environment variables.

        ``A2AT_LLM_PROVIDER``, ``A2AT_LLM_MODEL`` and ``A2AT_LLM_API_KEY`` are required and must be
        non-empty after merging the file with the environment; a key defined empty in the file
        (``KEY=``) does not fall back to the environment. Every other ``A2AT_LLM_*`` key is optional.

        Args:
            env_path: explicitly supplied ``.env`` file, or ``None`` to use the default path.
            default_path: optional default path override used when ``env_path`` is ``None``; a
                missing default file is tolerated and leaves the environment as the only source.

        Returns:
            the validated LLM client configuration.

        Raises:
            LLMConfigError: when an explicitly supplied ``env_path`` does not exist, when a required
                key is missing or empty, or when a value is invalid.
        """
        try:
            resolved = load_config_values(env_path, default_path=default_path or default_env_path())
        except ConfigFileNotFoundError as exc:
            raise LLMConfigError(f"LLM config file does not exist: {env_path}") from exc

        values = resolved.values
        provider = str(values.get("A2AT_LLM_PROVIDER", "")).strip()
        model = str(values.get("A2AT_LLM_MODEL", "")).strip()
        api_key = str(values.get("A2AT_LLM_API_KEY", "")).strip()
        if not provider or not model:
            raise LLMConfigError(
                "A2AT_LLM_PROVIDER and A2AT_LLM_MODEL must be set in the .env file or OS environment"
            )
        if not api_key:
            raise LLMConfigError("A2AT_LLM_API_KEY must be set in the .env file or OS environment")

        history_window = coerce_bounded_int(
            values.get("A2AT_LLM_HISTORY_WINDOW", "10"),
            "A2AT_LLM_HISTORY_WINDOW",
            max_value=_MAX_HISTORY_WINDOW,
        )
        session_max_total = coerce_bounded_int(
            values.get("A2AT_LLM_SESSION_MAX_TOTAL", "300"),
            "A2AT_LLM_SESSION_MAX_TOTAL",
            max_value=_MAX_SESSION_MAX_TOTAL,
        )
        session_max_per_provider = coerce_bounded_int(
            values.get("A2AT_LLM_SESSION_MAX_PER_PROVIDER", "100"),
            "A2AT_LLM_SESSION_MAX_PER_PROVIDER",
            max_value=_MAX_SESSION_MAX_PER_PROVIDER,
        )
        if session_max_total < session_max_per_provider:
            raise LLMConfigError(
                "A2AT_LLM_SESSION_MAX_TOTAL must be greater than or equal to A2AT_LLM_SESSION_MAX_PER_PROVIDER"
            )

        return LLMClientConfig(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=str(values.get("A2AT_LLM_BASE_URL", "")).strip() or None,
            history_window=history_window,
            max_tokens=coerce_max_tokens(values.get("A2AT_LLM_MAX_TOKENS")),
            temperature=coerce_optional_float(
                values.get("A2AT_LLM_TEMPERATURE"), "A2AT_LLM_TEMPERATURE", minimum=0
            ),
            timeout_seconds=coerce_optional_float(
                values.get("A2AT_LLM_TIMEOUT_SECONDS"),
                "A2AT_LLM_TIMEOUT_SECONDS",
                minimum=0,
                exclusive_minimum=True,
            ),
            session_max_total=session_max_total,
            session_max_per_provider=session_max_per_provider,
            reasoning_effort=coerce_reasoning_effort(values.get("A2AT_LLM_REASONING_EFFORT")),
            extra_body=coerce_extra_body(values.get("A2AT_LLM_EXTRA_BODY"), "A2AT_LLM_EXTRA_BODY"),
            response_format=coerce_response_format(
                values.get("A2AT_LLM_RESPONSE_FORMAT"), "A2AT_LLM_RESPONSE_FORMAT"
            ),
            timeout_retries=coerce_timeout_retries(
                values.get("A2AT_LLM_TIMEOUT_RETRIES"), "A2AT_LLM_TIMEOUT_RETRIES"
            ),
            ssl_verify=coerce_boolean(values.get("A2AT_LLM_SSL_VERIFY"), "A2AT_LLM_SSL_VERIFY", default=True),
            detail_log_enabled=coerce_boolean(
                values.get("A2AT_LLM_DETAIL_LOG_ENABLED"),
                "A2AT_LLM_DETAIL_LOG_ENABLED",
                default=False,
            ),
        )
