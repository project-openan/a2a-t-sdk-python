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

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from a2a_t.llm.errors import LLMConfigError
from tests.support import ManagedTempDirTestCase


class LLMConfigLoaderTest(ManagedTempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        environment_patch = mock.patch.dict(os.environ, {}, clear=True)
        environment_patch.start()
        self.addCleanup(environment_patch.stop)

    def _write_env(self, body: str) -> Path:
        env_path = self.make_temp_dir("llm_config_loader_env") / ".env"
        env_path.write_text(body, encoding="utf-8")
        return env_path

    def test_load_returns_llm_client_config_from_dotenv(self) -> None:
        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    "A2AT_LLM_BASE_URL=https://example.test/v1",
                    "A2AT_LLM_HISTORY_WINDOW=6",
                    "A2AT_LLM_TEMPERATURE=0.1",
                    "A2AT_LLM_MAX_TOKENS=128",
                    "A2AT_LLM_TIMEOUT_SECONDS=30.5",
                    "A2AT_LLM_SESSION_MAX_TOTAL=40",
                    "A2AT_LLM_SESSION_MAX_PER_PROVIDER=20",
                ]
            )
            + "\n"
        )

        from a2a_t.llm.config_loader import LLMConfigLoader

        config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.provider, "openai")
        self.assertEqual(config.model, "gpt-4o-mini")
        self.assertEqual(config.api_key, "sk-test")
        self.assertEqual(config.base_url, "https://example.test/v1")
        self.assertEqual(config.history_window, 6)
        self.assertEqual(config.temperature, 0.1)
        self.assertEqual(config.max_tokens, 128)
        self.assertEqual(config.timeout_seconds, 30.5)
        self.assertEqual(config.session_max_total, 40)
        self.assertEqual(config.session_max_per_provider, 20)

    def test_load_uses_existing_defaults_for_optional_values(self) -> None:
        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                ]
            )
            + "\n"
        )

        from a2a_t.llm.config_loader import LLMConfigLoader

        config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.history_window, 10)
        self.assertEqual(config.session_max_total, 300)
        self.assertEqual(config.session_max_per_provider, 100)
        self.assertIsNone(config.base_url)
        from a2a_t.llm.config_loader import DEFAULT_MAX_TOKENS

        self.assertEqual(config.max_tokens, DEFAULT_MAX_TOKENS)
        self.assertIsNone(config.temperature)
        self.assertIsNone(config.timeout_seconds)
        self.assertTrue(config.ssl_verify)
        self.assertFalse(config.detail_log_enabled)
        self.assertIsNone(config.extra_body)
        self.assertEqual(config.timeout_retries, 0)

    def test_load_uses_environment_when_default_file_is_missing(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        missing_path = self.make_temp_dir("llm_config_loader_default_missing") / ".env"
        environment = {
            "A2AT_LLM_PROVIDER": "openai",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
            "A2AT_LLM_BASE_URL": "https://env.example.test/v1",
            "A2AT_LLM_HISTORY_WINDOW": "7",
            "A2AT_LLM_MAX_TOKENS": "256",
            "A2AT_LLM_SSL_VERIFY": "false",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            config = LLMConfigLoader.load(default_path=missing_path)

        self.assertEqual(config.provider, "openai")
        self.assertEqual(config.model, "env-model")
        self.assertEqual(config.api_key, "sk-env")
        self.assertEqual(config.base_url, "https://env.example.test/v1")
        self.assertEqual(config.history_window, 7)
        self.assertEqual(config.max_tokens, 256)
        self.assertFalse(config.ssl_verify)

    def test_load_merges_environment_and_prefers_file_values(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "A2AT_LLM_PROVIDER=openai\n"
            "A2AT_LLM_MODEL=file-model\n"
        )
        environment = {
            "A2AT_LLM_PROVIDER": "other-provider",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
            "A2AT_LLM_BASE_URL": "https://env.example.test/v1",
            "A2AT_LLM_HISTORY_WINDOW": "8",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.provider, "openai")
        self.assertEqual(config.model, "file-model")
        self.assertEqual(config.api_key, "sk-env")
        self.assertEqual(config.base_url, "https://env.example.test/v1")
        self.assertEqual(config.history_window, 8)

    def test_load_empty_file_value_does_not_fall_back_to_environment(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "A2AT_LLM_PROVIDER=openai\n"
            "A2AT_LLM_MODEL=file-model\n"
            "A2AT_LLM_API_KEY=\n"
        )
        environment = {
            "A2AT_LLM_PROVIDER": "other-provider",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-must-not-leak",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(LLMConfigError) as raised:
                LLMConfigLoader.load(env_path)

        self.assertIn(".env file or OS environment", str(raised.exception))
        self.assertNotIn("sk-must-not-leak", str(raised.exception))

    def test_load_preserves_environment_interpolation(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "A2AT_LLM_PROVIDER=openai\n"
            "A2AT_LLM_MODEL=file-model\n"
            "A2AT_LLM_API_KEY=${A2AT_TEST_LLM_INTERPOLATED_KEY}\n"
        )
        with mock.patch.dict(os.environ, {"A2AT_TEST_LLM_INTERPOLATED_KEY": "sk-interpolated"}, clear=True):
            config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.api_key, "sk-interpolated")

    def test_load_rejects_invalid_environment_values(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        missing_path = self.make_temp_dir("llm_config_loader_invalid_env") / ".env"
        environment = {
            "A2AT_LLM_PROVIDER": "openai",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
            "A2AT_LLM_HISTORY_WINDOW": "not-an-integer",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_HISTORY_WINDOW"):
                LLMConfigLoader.load(default_path=missing_path)

    def test_load_max_tokens_none_disables_the_cap(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw in ("none", "null", "NONE", " null "):
            with self.subTest(raw=raw):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_MAX_TOKENS={raw}",
                        ]
                    )
                    + "\n"
                )
                self.assertIsNone(LLMConfigLoader.load(env_path).max_tokens)

    def test_load_rejects_zero_or_negative_max_tokens(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw in ("0", "-1"):
            with self.subTest(raw=raw):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_MAX_TOKENS={raw}",
                        ]
                    )
                    + "\n"
                )
                with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_MAX_TOKENS"):
                    LLMConfigLoader.load(env_path)

    def test_load_parses_extra_body(self) -> None:
        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    'A2AT_LLM_EXTRA_BODY={"chat_template_kwargs":{"enable_thinking":false}}',
                ]
            )
            + "\n"
        )

        from a2a_t.llm.config_loader import LLMConfigLoader

        config = LLMConfigLoader.load(env_path)

        self.assertEqual(
            config.extra_body,
            {"chat_template_kwargs": {"enable_thinking": False}},
        )

    def test_load_rejects_an_extra_body_that_is_not_a_json_object(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw_value in ["not-json", "[]", '"text"', "42"]:
            with self.subTest(raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_EXTRA_BODY={raw_value}",
                        ]
                    )
                    + "\n"
                )

                with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_EXTRA_BODY"):
                    LLMConfigLoader.load(env_path)

    def test_load_parses_timeout_retries(self) -> None:
        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    "A2AT_LLM_TIMEOUT_RETRIES=2",
                ]
            )
            + "\n"
        )

        from a2a_t.llm.config_loader import LLMConfigLoader

        config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.timeout_retries, 2)

    def test_load_rejects_an_invalid_timeout_retries_value(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw_value in ["abc", "-1", "6"]:
            with self.subTest(raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_TIMEOUT_RETRIES={raw_value}",
                        ]
                    )
                    + "\n"
                )

                with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_TIMEOUT_RETRIES"):
                    LLMConfigLoader.load(env_path)

    def test_load_rejects_unusable_timeout_and_temperature_values(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        cases = [
            ("A2AT_LLM_TIMEOUT_SECONDS", raw) for raw in ["0", "-5", "nan", "inf", "-inf"]
        ] + [("A2AT_LLM_TEMPERATURE", raw) for raw in ["-3", "nan", "inf"]]
        for key, raw_value in cases:
            with self.subTest(key=key, raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"{key}={raw_value}",
                        ]
                    )
                    + "\n"
                )

                with self.assertRaisesRegex(LLMConfigError, key):
                    LLMConfigLoader.load(env_path)

    def test_load_accepts_boundary_timeout_and_temperature_values(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "A2AT_LLM_PROVIDER=openai\nA2AT_LLM_MODEL=gpt-4o-mini\nA2AT_LLM_API_KEY=sk-test\n"
            "A2AT_LLM_TIMEOUT_SECONDS=0.5\nA2AT_LLM_TEMPERATURE=0\n"
        )

        config = LLMConfigLoader.load(env_path)

        self.assertEqual(config.timeout_seconds, 0.5)
        self.assertEqual(config.temperature, 0.0)

    def test_load_parses_the_response_format(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw_value, expected in [("json_object", "json_object"), ("json_schema", "json_schema")]:
            with self.subTest(raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_RESPONSE_FORMAT={raw_value}",
                        ]
                    )
                    + "\n"
                )

                self.assertEqual(LLMConfigLoader.load(env_path).response_format, expected)

    def test_load_defaults_the_response_format_to_json_schema(self) -> None:
        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                ]
            )
            + "\n"
        )

        from a2a_t.llm.config_loader import LLMConfigLoader

        self.assertEqual(LLMConfigLoader.load(env_path).response_format, "json_schema")

    def test_load_rejects_an_unknown_response_format(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    "A2AT_LLM_RESPONSE_FORMAT=yaml",
                ]
            )
            + "\n"
        )

        with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_RESPONSE_FORMAT"):
            LLMConfigLoader.load(env_path)

    def test_load_parses_detail_log_enabled(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw_value, expected in [("false", False), ("FALSE", False), ("true", True), ("  true  ", True)]:
            with self.subTest(raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_DETAIL_LOG_ENABLED={raw_value}",
                        ]
                    )
                    + "\n"
                )

                config = LLMConfigLoader.load(env_path)

                self.assertIs(config.detail_log_enabled, expected)

    def test_load_rejects_invalid_detail_log_enabled_value(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    "A2AT_LLM_DETAIL_LOG_ENABLED=maybe",
                ]
            )
            + "\n"
        )

        with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_DETAIL_LOG_ENABLED"):
            LLMConfigLoader.load(env_path)

    def test_load_parses_ssl_verify(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        for raw_value, expected in [("false", False), ("FALSE", False), ("true", True), ("  true  ", True)]:
            with self.subTest(raw_value=raw_value):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            f"A2AT_LLM_SSL_VERIFY={raw_value}",
                        ]
                    )
                    + "\n"
                )

                config = LLMConfigLoader.load(env_path)

                self.assertIs(config.ssl_verify, expected)

    def test_load_rejects_invalid_ssl_verify_value(self) -> None:
        from a2a_t.llm.config_loader import LLMConfigLoader

        env_path = self._write_env(
            "\n".join(
                [
                    "A2AT_LLM_PROVIDER=openai",
                    "A2AT_LLM_MODEL=gpt-4o-mini",
                    "A2AT_LLM_API_KEY=sk-test",
                    "A2AT_LLM_SSL_VERIFY=maybe",
                ]
            )
            + "\n"
        )

        with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_SSL_VERIFY"):
            LLMConfigLoader.load(env_path)

    def test_load_rejects_missing_env_file(self) -> None:
        env_path = self.make_temp_dir("llm_config_loader_missing_env") / "missing.env"

        from a2a_t.llm.config_loader import LLMConfigLoader

        with self.assertRaises(LLMConfigError):
            LLMConfigLoader.load(env_path)

    def test_load_rejects_missing_provider_model_or_api_key(self) -> None:
        cases = [
            "A2AT_LLM_MODEL=gpt-4o-mini\nA2AT_LLM_API_KEY=sk-test\n",
            "A2AT_LLM_PROVIDER=openai\nA2AT_LLM_API_KEY=sk-test\n",
            "A2AT_LLM_PROVIDER=openai\nA2AT_LLM_MODEL=gpt-4o-mini\n",
            "A2AT_LLM_PROVIDER=openai\nA2AT_LLM_MODEL=gpt-4o-mini\nA2AT_LLM_API_KEY=   \n",
        ]

        from a2a_t.llm.config_loader import LLMConfigLoader

        for index, body in enumerate(cases):
            with self.subTest(index=index):
                env_path = self._write_env(body)
                with self.assertRaises(LLMConfigError):
                    LLMConfigLoader.load(env_path)

    def test_load_rejects_invalid_numeric_values(self) -> None:
        cases = [
            ("A2AT_LLM_HISTORY_WINDOW=abc", "A2AT_LLM_HISTORY_WINDOW"),
            ("A2AT_LLM_MAX_TOKENS=abc", "A2AT_LLM_MAX_TOKENS"),
            ("A2AT_LLM_TEMPERATURE=abc", "A2AT_LLM_TEMPERATURE"),
            ("A2AT_LLM_TIMEOUT_SECONDS=abc", "A2AT_LLM_TIMEOUT_SECONDS"),
            ("A2AT_LLM_SESSION_MAX_TOTAL=abc", "A2AT_LLM_SESSION_MAX_TOTAL"),
            ("A2AT_LLM_SESSION_MAX_PER_PROVIDER=abc", "A2AT_LLM_SESSION_MAX_PER_PROVIDER"),
        ]

        from a2a_t.llm.config_loader import LLMConfigLoader

        for line, key in cases:
            with self.subTest(key=key):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            line,
                        ]
                    )
                    + "\n"
                )
                with self.assertRaisesRegex(LLMConfigError, key):
                    LLMConfigLoader.load(env_path)

    def test_load_preserves_session_limit_validation(self) -> None:
        cases = [
            ("A2AT_LLM_HISTORY_WINDOW=101", "A2AT_LLM_HISTORY_WINDOW"),
            ("A2AT_LLM_SESSION_MAX_TOTAL=3001", "A2AT_LLM_SESSION_MAX_TOTAL"),
            ("A2AT_LLM_SESSION_MAX_PER_PROVIDER=1001", "A2AT_LLM_SESSION_MAX_PER_PROVIDER"),
            ("A2AT_LLM_SESSION_MAX_TOTAL=10\nA2AT_LLM_SESSION_MAX_PER_PROVIDER=20", "SESSION_MAX_TOTAL"),
        ]

        from a2a_t.llm.config_loader import LLMConfigLoader

        for lines, expected_message in cases:
            with self.subTest(lines=lines):
                env_path = self._write_env(
                    "\n".join(
                        [
                            "A2AT_LLM_PROVIDER=openai",
                            "A2AT_LLM_MODEL=gpt-4o-mini",
                            "A2AT_LLM_API_KEY=sk-test",
                            lines,
                        ]
                    )
                    + "\n"
                )
                with self.assertRaisesRegex(LLMConfigError, expected_message):
                    LLMConfigLoader.load(env_path)
