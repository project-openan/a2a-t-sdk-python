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

import inspect
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))


from a2a_t.config.errors import ConfigFileNotFoundError
from a2a_t.core.errors.catalog import ErrorCatalog
from a2a_t.llm.errors import LLMConfigError
from a2a_t.llm.models import LLMClientConfig
from a2a_t.server.prompt_compliance.models import PromptComplianceFailure, PromptComplianceResult
from tests.support import TEST_ENV_PATH, ManagedTempDirTestCase


def build_llm_config() -> LLMClientConfig:
    return LLMClientConfig(
        provider="openai",
        model="gpt-4o-mini",
        api_key="sk-test",
        base_url=None,
        history_window=10,
        max_tokens=None,
        temperature=None,
        timeout_seconds=None,
        session_max_total=300,
        session_max_per_provider=100,
    )


class FakePromptComplianceOrchestrator:
    def __init__(self, result: PromptComplianceResult) -> None:
        self._result = result
        self.calls: list[dict[str, object]] = []

    def check(self, *, processed_prompt_text: str) -> PromptComplianceResult:
        self.calls.append(
            {
                "processed_prompt_text": processed_prompt_text,
            }
        )
        return self._result


class FakePromptComplianceBuilder:
    def __init__(self, orchestrator: FakePromptComplianceOrchestrator) -> None:
        self._orchestrator = orchestrator
        self.calls: list[dict[str, object]] = []

    def build(self, **kwargs: object) -> FakePromptComplianceOrchestrator:
        self.calls.append(dict(kwargs))
        return self._orchestrator


class FakeLogger:
    def __init__(self) -> None:
        self.info_messages: list[tuple[str, tuple[object, ...]]] = []

    def info(self, message: str, *args: object) -> None:
        self.info_messages.append((message, args))


class A2ATServerTest(unittest.TestCase):
    def test_constructor_signature_remains_stable(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        signature = inspect.signature(A2ATServer.__init__)

        self.assertEqual(list(signature.parameters), ["self", "env_path", "logger"])
        self.assertEqual(signature.parameters["env_path"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertEqual(signature.parameters["logger"].kind, inspect.Parameter.KEYWORD_ONLY)

    def test_a2at_server_delegates_prompt_compliance_with_configured_llm(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        compliance_result = PromptComplianceResult(
            success=False,
            failure=PromptComplianceFailure(
                code=ErrorCatalog.SLOT_RULE_VIOLATION.value,
                message="Site format is invalid.",
                stage="slot_validation",
            ),
        )
        compliance = FakePromptComplianceOrchestrator(compliance_result)
        compliance_builder = FakePromptComplianceBuilder(compliance)
        logger = FakeLogger()
        llm_config = build_llm_config()
        llm_client = object()

        with (
            patch("a2a_t.server.a2at_server._default_env_path", return_value=TEST_ENV_PATH),
            patch("a2a_t.server.a2at_server.LLMConfigLoader.load", return_value=llm_config) as load_llm_config,
            patch("a2a_t.server.a2at_server.LLMClientFactory.create", return_value=llm_client) as create_llm_client,
            patch("a2a_t.server.a2at_server.PromptComplianceOrchestratorBuilder", return_value=compliance_builder),
        ):
            server = A2ATServer(logger=logger)

            self.assertEqual(
                server.check_task_prompt(processed_prompt_text="prompt"),
                PromptComplianceResult(
                    success=False,
                    failure=PromptComplianceFailure(
                        code=ErrorCatalog.SLOT_RULE_VIOLATION.value,
                        message="Site format is invalid.",
                        stage="slot_validation",
                    ),
                ),
            )

        load_llm_config.assert_called_once_with(None, default_path=TEST_ENV_PATH)
        create_llm_client.assert_called_once_with(llm_config.provider, llm_config, logger=logger)
        # The builder receives the observability-wrapped client (spec 2.2 A2ATLLMClientDecorator)
        # whose inner is the factory product.
        self.assertIs(compliance_builder.calls[0]["llm_client"]._inner, llm_client)
        self.assertEqual(
            compliance.calls,
            [
                {
                    "processed_prompt_text": "prompt",
                }
            ],
        )
        self.assertIs(compliance_builder.calls[0]["logger"], logger)

    def test_check_task_prompt_returns_success_only_when_compliance_passes(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        compliance = FakePromptComplianceOrchestrator(PromptComplianceResult(success=True))
        compliance_builder = FakePromptComplianceBuilder(compliance)

        with (
            patch("a2a_t.server.a2at_server._default_env_path", return_value=TEST_ENV_PATH),
            patch("a2a_t.server.a2at_server.LLMConfigLoader.load", return_value=build_llm_config()),
            patch("a2a_t.server.a2at_server.LLMClientFactory.create", return_value=object()),
            patch("a2a_t.server.a2at_server.PromptComplianceOrchestratorBuilder", return_value=compliance_builder),
        ):
            server = A2ATServer()

            self.assertEqual(
                server.check_task_prompt(processed_prompt_text="prompt"),
                PromptComplianceResult(success=True),
            )


class A2ATServerPromptResourceTimingTest(ManagedTempDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self.make_temp_dir("a2at_server_prompt_timing")

    def _write_resource_file(self, relative_path: str, content: str) -> None:
        path = self.root / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _write_env(self) -> Path:
        env_path = self.root / "server.env"
        env_path.write_text(
            "\n".join(
                [
                    "A2AT_LANGUAGE=en-US",
                    "A2AT_PROMPT_SOURCE_TYPE=local_file",
                    f"A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR={self.root}",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        return env_path

    def test_constructor_uses_environment_when_default_file_is_missing(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        compliance_builder = FakePromptComplianceBuilder(
            FakePromptComplianceOrchestrator(PromptComplianceResult(success=True))
        )
        llm_client = object()
        missing_path = self.root / "missing-default.env"
        environment = {
            "A2AT_LANGUAGE": "zh-CN",
            "A2AT_INPUT_TEXT_MAX_CHARS": "222",
            "A2AT_LLM_PROVIDER": "openai",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
        }

        with (
            patch.dict(os.environ, environment, clear=True),
            patch("a2a_t.server.a2at_server._default_env_path", return_value=missing_path),
            patch("a2a_t.server.a2at_server.LLMClientFactory.create", return_value=llm_client) as create_llm_client,
            patch("a2a_t.server.a2at_server.PromptComplianceOrchestratorBuilder", return_value=compliance_builder),
        ):
            server = A2ATServer()

        self.assertEqual(server._config.prompt.language, "zh-CN")
        self.assertEqual(server._config.input_limits.max_text_chars, 222)
        llm_config = create_llm_client.call_args.args[1]
        self.assertEqual(llm_config.model, "env-model")
        self.assertEqual(llm_config.api_key, "sk-env")

    def test_constructor_still_rejects_an_explicit_missing_file(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        environment = {
            "A2AT_LLM_PROVIDER": "openai",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
        }
        with patch.dict(os.environ, environment, clear=True):
            with self.assertRaises(ConfigFileNotFoundError):
                A2ATServer(env_path=self.root / "missing-explicit.env")

    def test_constructor_with_an_empty_file_requires_the_llm_keys(self) -> None:
        from a2a_t.server.a2at_server import A2ATServer

        empty_path = self.root / "empty.env"
        empty_path.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_PROVIDER and A2AT_LLM_MODEL"):
                A2ATServer(env_path=empty_path)
        with patch.dict(os.environ, {"A2AT_LLM_PROVIDER": "openai", "A2AT_LLM_MODEL": "env-model"}, clear=True):
            with self.assertRaisesRegex(LLMConfigError, "A2AT_LLM_API_KEY"):
                A2ATServer(env_path=empty_path)

        environment = {
            "A2AT_LLM_PROVIDER": "openai",
            "A2AT_LLM_MODEL": "env-model",
            "A2AT_LLM_API_KEY": "sk-env",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("a2a_t.server.a2at_server.LLMClientFactory.create", return_value=object()) as create_llm_client,
            patch(
                "a2a_t.server.a2at_server.PromptComplianceOrchestratorBuilder",
                return_value=FakePromptComplianceBuilder(
                    FakePromptComplianceOrchestrator(PromptComplianceResult(success=True))
                ),
            ),
        ):
            A2ATServer(env_path=empty_path)

        llm_config = create_llm_client.call_args.args[1]
        self.assertEqual(llm_config.model, "env-model")
        self.assertEqual(llm_config.api_key, "sk-env")

    def test_check_task_prompt_still_fails_at_call_time_when_packaged_prompts_are_missing(self) -> None:
        from a2a_t.common.prompt_resources.packaged_access import PackagedResourceReader
        from a2a_t.core.errors.exceptions import A2ATError
        from a2a_t.server.a2at_server import A2ATServer

        self._write_resource_file(
            "scenarios/en-US/scenarios.json",
            '{"scenarios":[{"scenario_code":"ran-energy-saving","scenario_name":"Energy Saving","description":"Used for energy saving analysis.","example":"Analyze site power usage and suggest optimization."}]}',
        )
        env_path = self._write_env()

        original_read_text = PackagedResourceReader.read_text

        def missing_prompts_read_text(self: object, key: object) -> str:
            if key.relative_path().startswith("prompt_resources/prompts/"):
                raise A2ATError(f"Failed to read resource '{key.relative_path()}'.")
            return original_read_text(self, key)

        with (
            patch("a2a_t.server.a2at_server.LLMConfigLoader.load", return_value=build_llm_config()),
            patch("a2a_t.server.a2at_server.LLMClientFactory.create", return_value=object()),
            patch.object(PackagedResourceReader, "read_text", missing_prompts_read_text),
        ):
            server = A2ATServer(env_path=env_path)

            result = server.check_task_prompt(processed_prompt_text="processed body")

        self.assertFalse(result.success)
        assert result.failure is not None
        self.assertEqual(result.failure.code, ErrorCatalog.TEMPLATE_LOAD_FAILED.value)
        self.assertEqual(result.failure.stage, "preparation")
        self.assertTrue(result.failure.message.startswith("Failed to read template resource"))


if __name__ == "__main__":
    unittest.main()
