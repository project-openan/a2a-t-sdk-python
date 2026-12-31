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

"""OpenAI-compatible LLM provider client."""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from openai import APITimeoutError, OpenAI

from a2a_t.llm.config_loader import coerce_reasoning_effort
from a2a_t.llm.errors import LLMConfigError, LLMRuntimeError
from a2a_t.llm.models import LLMClientConfig, LLMResponse
from a2a_t.llm.provider import LLMClient

STRUCTURED_OUTPUT_SCHEMA_NAME = "structured_output"

# A "{" followed by a quoted key or a "}" starts an object, any other "{" is taken for prose.
_OBJECT_START = re.compile(r"""\{\s*["'}]""")
# The closing quote is optional: a string that was cut off runs to the end of the text.
_STRING_OR_BRACE = re.compile(r'"(?:\\.|[^"\\])*"?|[{}]', re.DOTALL)


class OpenAIClient(LLMClient):
    """LLM client for providers exposing an OpenAI-compatible chat API."""

    def __init__(self, config: LLMClientConfig, logger: Any | None = None) -> None:
        if not config.api_key.strip():
            raise LLMConfigError(f"{config.provider} client requires a non-empty api_key")
        self._config = config
        self._logger = logger if logger is not None else logging.getLogger(__name__)
        self._call_logger = logging.getLogger("a2a_t.llm.call")
        self._client: Any | None = None

    @property
    def provider(self) -> str:
        """Return the configured provider name."""
        return self._config.provider

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self._config.base_url:
            raise LLMConfigError(f"{self._config.provider} client requires a non-empty base_url")
        client_options: dict[str, Any] = {
            "api_key": self._config.api_key,
            "base_url": self._config.base_url,
        }
        # Blank A2AT_LLM_TIMEOUT_SECONDS means the provider default: the openai SDK treats an
        # explicit timeout=None as "no timeout at all", so only pass a configured value.
        if self._config.timeout_seconds is not None:
            client_options["timeout"] = self._config.timeout_seconds
        if not self._config.ssl_verify:
            self._logger.warning(
                "TLS certificate chain and hostname verification are disabled for the %s LLM client"
                " (A2AT_LLM_SSL_VERIFY=false); use only in controlled environments with trusted networks",
                self._config.provider,
            )
            client_options["http_client"] = httpx.Client(verify=False)
        self._client = OpenAI(**client_options)
        return self._client

    def structured(
        self,
        *,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
        temperature: float | None = None,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
    ) -> LLMResponse:
        """Generate a structured response constrained by a JSON schema."""
        effective_temperature = temperature if temperature is not None else self._config.temperature
        payload = self._build_structured_payload(
            messages=messages,
            json_schema=json_schema,
            temperature=effective_temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
        )
        started = time.perf_counter()
        debug_enabled = self._call_logger.isEnabledFor(logging.DEBUG)
        if debug_enabled:
            self._log_request(payload)
        attempts = self._config.timeout_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                raw_response = self._get_client().chat.completions.create(**payload)
                break
            except LLMConfigError:
                raise
            except APITimeoutError as exc:
                if attempt >= attempts:
                    if debug_enabled:
                        self._log_error(started, exc)
                    raise LLMRuntimeError(
                        f"{self._config.provider} invocation timed out after {attempts} attempt(s): {exc}"
                    ) from exc
                self._logger.warning(
                    "%s invocation timed out (attempt %s/%s); retrying",
                    self._config.provider,
                    attempt,
                    attempts,
                )
            except Exception as exc:  # pragma: no cover - provider failure path
                if debug_enabled:
                    self._log_error(started, exc)
                raise LLMRuntimeError(f"{self._config.provider} invocation failed: {exc}") from exc
        else:  # pragma: no cover - the loop always breaks or raises
            raise RuntimeError("unreachable")
        try:
            response = self._parse_response(raw_response)
        except LLMRuntimeError as exc:
            if debug_enabled:
                self._log_error(started, exc)
            raise
        if debug_enabled:
            self._log_response(started, raw_response, response)
        return response

    def _build_structured_payload(
        self,
        *,
        messages: list[dict[str, str]],
        json_schema: dict[str, Any],
        temperature: float | None,
        max_tokens: int | None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": messages,
            "response_format": self._response_format(json_schema),
        }
        if temperature is not None:
            payload["temperature"] = temperature
        resolved_max_tokens = max_tokens if max_tokens is not None else self._config.max_tokens
        if resolved_max_tokens is not None:
            payload["max_tokens"] = resolved_max_tokens
        # Java parity: the reasoning effort is only forwarded when configured with a non-blank
        # value, so non-reasoning models never receive the parameter. A non-None per-call
        # override takes precedence over the client-level configuration.
        per_call_effort = coerce_reasoning_effort(reasoning_effort) if reasoning_effort is not None else None
        effective_effort = per_call_effort if per_call_effort is not None else self._config.reasoning_effort
        if effective_effort:
            payload["reasoning_effort"] = effective_effort
        if self._config.extra_body:
            payload["extra_body"] = dict(self._config.extra_body)
        return payload

    def _response_format(self, json_schema: dict[str, Any]) -> dict[str, Any]:
        """Return the request ``response_format`` selected by the configuration."""
        if self._config.response_format == "json_schema":
            return {
                "type": "json_schema",
                "json_schema": {"name": STRUCTURED_OUTPUT_SCHEMA_NAME, "schema": json_schema},
            }
        return {"type": "json_object"}

    def _parse_response(self, response: Any) -> LLMResponse:
        usage = getattr(response, "usage", None)
        token_usage: dict[str, int] = {}
        if usage is not None:
            prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
            completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
            total_tokens = int(getattr(usage, "total_tokens", 0) or 0) or (prompt_tokens + completion_tokens)
            token_usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total_tokens,
            }
            cached_tokens = _cached_tokens(usage)
            if cached_tokens is not None:
                token_usage["cached"] = cached_tokens
        return LLMResponse(
            content=self._extract_json_object_string(response),
            model=str(getattr(response, "model", self._config.model)),
            usage=token_usage,
            metadata={"response": response},
        )

    def _log_request(self, payload: dict[str, Any]) -> None:
        messages_json = json.dumps(payload["messages"], ensure_ascii=False)
        temperature = payload.get("temperature")
        max_tokens = payload.get("max_tokens")
        self._call_logger.debug(
            "llm_call event=request ts=%s provider=%s model=%s messages=%s chars=%s temperature=%s max_tokens=%s",
            self._utc_now(),
            self._config.provider,
            self._config.model,
            len(payload["messages"]),
            len(messages_json),
            "-" if temperature is None else temperature,
            "-" if max_tokens is None else max_tokens,
        )
        if self._config.detail_log_enabled:
            self._call_logger.debug(
                "llm_call event=request_body ts=%s provider=%s model=%s messages_json=%s",
                self._utc_now(),
                self._config.provider,
                self._config.model,
                messages_json,
            )

    def _log_response(self, started: float, raw_response: Any, response: LLMResponse) -> None:
        usage = response.usage
        self._call_logger.debug(
            "llm_call event=response ts=%s provider=%s model=%s elapsed_ms=%s prompt_tokens=%s"
            " completion_tokens=%s total_tokens=%s content_chars=%s response_id=%s",
            self._utc_now(),
            self._config.provider,
            response.model,
            self._elapsed_ms(started),
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
            usage.get("total_tokens", 0),
            len(response.content),
            getattr(raw_response, "id", None) or "-",
        )
        if self._config.detail_log_enabled:
            self._call_logger.debug(
                "llm_call event=response_body ts=%s provider=%s model=%s content=%s",
                self._utc_now(),
                self._config.provider,
                response.model,
                response.content,
            )

    def _log_error(self, started: float, exc: Exception) -> None:
        self._call_logger.debug(
            "llm_call event=error ts=%s provider=%s model=%s elapsed_ms=%s error_code=%s error=%s",
            self._utc_now(),
            self._config.provider,
            self._config.model,
            self._elapsed_ms(started),
            type(exc).__name__,
            str(exc),
        )

    @staticmethod
    def _elapsed_ms(started: float) -> str:
        return f"{(time.perf_counter() - started) * 1000.0:.1f}"

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def _extract_json_object_string(self, response: Any) -> str:
        raw_content = self._extract_message_text(response)
        # Java parity guard of the reasoning models: a blank content (the reasoning went into the
        # reasoning channel, or the model was rate limited) is a coded response-contract violation,
        # never a silent empty string.
        if raw_content is None or not raw_content.strip():
            raise LLMRuntimeError(f"{self._config.provider} returned empty content (rate limit or model timeout)")
        candidate = self._extract_json_object(raw_content)
        if candidate is None:
            raise LLMRuntimeError(
                f"{self._config.provider} returned invalid json: no JSON object found in response"
            )
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise LLMRuntimeError(f"{self._config.provider} returned invalid json: {exc}") from exc
        if not isinstance(parsed, dict):
            raise LLMRuntimeError(f"{self._config.provider} must return a JSON object string")
        return candidate

    @staticmethod
    def _extract_json_object(content: str) -> str | None:
        """Tolerantly extract the outermost JSON object string from raw LLM content.

        Handles three common cases where an OpenAI-compatible proxy does not enforce
        ``response_format: json_object``:
        1. Markdown code fences: `````json\\n{...}\\n````` or `````\\n{...}\\n`````.
        2. Leading/trailing prose around the JSON object.
        3. Nested braces inside string values, invalid ``{...}`` blocks before the real
           object and an unclosed ``{`` in the prose before it.

        A malformed object is skipped as a whole and a cut-off one gives ``None``. An object nested
        in them is not the answer: ``{"matched": true, "slots": {"b": 1}`` never gives ``{"b": 1}``.
        """
        text = content.strip()
        # Strip markdown code fences.
        if text.startswith("```"):
            newline_idx = text.find("\n")
            if newline_idx != -1:
                text = text[newline_idx + 1:]
            if text.endswith("```"):
                text = text[:-3]
            text = text.strip()
        # Fast path: the whole thing is already valid JSON.
        if _is_json(text):
            return text
        # Slow path: go through the text once and return the first complete JSON object. The end
        # of an object is found by counting braces, so it is decoded at most once and never
        # again from one of the objects nested in it.
        match = _OBJECT_START.search(text)
        while match:
            end = _find_object_end(text, match.start())
            if end == -1:
                # The reply was cut off.
                return None
            candidate = text[match.start():end]
            if _is_json(candidate):
                return candidate
            match = _OBJECT_START.search(text, end)
        return None

    def _extract_message_text(self, response: Any) -> str:
        choices = getattr(response, "choices", None) or []
        if not choices:
            raise LLMRuntimeError(f"{self._config.provider} response did not include any choices")
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None)
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                text = getattr(item, "text", None)
                if text is not None:
                    parts.append(str(text))
                elif isinstance(item, dict) and "text" in item:
                    parts.append(str(item["text"]))
                else:
                    parts.append(str(item))
            return "".join(parts)
        if content is None:
            raise LLMRuntimeError(f"{self._config.provider} response did not include message content")
        return str(content)


def _is_json(text: str) -> bool:
    """Report whether the text is valid JSON; JSON nested too deeply for the decoder is not."""
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _find_object_end(text: str, start: int) -> int:
    """Return the index after the ``}`` that closes the ``{`` at ``start``, or -1 if it is never closed."""
    depth = 0
    for token in _STRING_OR_BRACE.finditer(text, start):
        if token.group() == "{":
            depth += 1
        elif token.group() == "}":
            depth -= 1
            if depth == 0:
                return token.end()
    return -1


def _cached_tokens(usage: Any) -> int | None:
    """Return the cached-prefix token count reported by the provider, when present.

    OpenAI-compatible gateways report it as ``usage.prompt_tokens_details.cached_tokens``;
    DeepSeek's native endpoint reports it as ``usage.prompt_cache_hit_tokens``. ``None`` means the
    provider did not report a cache count (distinct from a reported miss of ``0``).
    """
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        if isinstance(details, dict):
            cached = details.get("cached_tokens")
        else:
            cached = getattr(details, "cached_tokens", None)
        if isinstance(cached, int) and not isinstance(cached, bool):
            return cached
    hit = getattr(usage, "prompt_cache_hit_tokens", None)
    if isinstance(hit, int) and not isinstance(hit, bool):
        return hit
    return None
