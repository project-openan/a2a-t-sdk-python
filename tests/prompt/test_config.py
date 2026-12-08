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
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = PROJECT_ROOT / "src"

if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from a2a_t.config.errors import ConfigFileNotFoundError
from a2a_t.config.source import DotEnvConfigSource
from tests.support import ManagedTempDirTestCase


class PromptConfigTest(ManagedTempDirTestCase):
    def test_dotenv_source_requires_python_dotenv_dependency(self) -> None:
        original_import = __import__

        def guarded_import(name: str, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
            if name == "dotenv":
                raise ModuleNotFoundError("No module named 'dotenv'")
            return original_import(name, globals, locals, fromlist, level)

        sys.modules.pop("a2a_t.config.source", None)
        try:
            with mock.patch("builtins.__import__", side_effect=guarded_import):
                with self.assertRaises(ModuleNotFoundError):
                    __import__("a2a_t.config.source")
        finally:
            sys.modules.pop("a2a_t.config.source", None)
            __import__("a2a_t.config.source")

    def test_dotenv_source_reads_values_from_env_file(self) -> None:
        temp_root = self.make_temp_dir("prompt_env")
        env_path = temp_root / ".env"
        env_path.write_text(
            "\n".join(
                [
                    "A2AT_PROMPT_LOCAL_DIR=./prompts",
                    "A2AT_PROMPT_ALLOWED_EXTENSIONS=.md,.json,.yaml",
                ]
            ),
            encoding="utf-8",
        )

        values = DotEnvConfigSource.load(env_path)

        self.assertEqual(values["A2AT_PROMPT_LOCAL_DIR"], "./prompts")
        self.assertEqual(values["A2AT_PROMPT_ALLOWED_EXTENSIONS"], ".md,.json,.yaml")

    def test_dotenv_source_raises_when_file_is_missing(self) -> None:
        missing_path = self.make_temp_dir("missing_prompt_env") / ".env"

        with self.assertRaises(ConfigFileNotFoundError):
            DotEnvConfigSource.load(missing_path)

    def test_dotenv_source_supports_quoted_values_in_env_file(self) -> None:
        temp_root = self.make_temp_dir("prompt_env_quoted")
        env_path = temp_root / ".env"
        env_path.write_text('A2AT_PROMPT_LOCAL_DIR="./quoted-prompts"\n', encoding="utf-8")

        values = DotEnvConfigSource.load(env_path)

        self.assertEqual(values["A2AT_PROMPT_LOCAL_DIR"], "./quoted-prompts")

    def test_dotenv_source_supports_export_prefix_in_env_file(self) -> None:
        temp_root = self.make_temp_dir("prompt_env_export")
        env_path = temp_root / ".env"
        env_path.write_text("export A2AT_PROMPT_LOCAL_DIR=./exported-prompts\n", encoding="utf-8")

        values = DotEnvConfigSource.load(env_path)

        self.assertEqual(values["A2AT_PROMPT_LOCAL_DIR"], "./exported-prompts")

    def test_dotenv_source_supports_environment_interpolation(self) -> None:
        temp_root = self.make_temp_dir("prompt_env_interpolation")
        env_path = temp_root / ".env"
        env_path.write_text("A2AT_LLM_API_KEY=${A2AT_TEST_INTERPOLATED_KEY}\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"A2AT_TEST_INTERPOLATED_KEY": "sk-interpolated"}):
            values = DotEnvConfigSource.load(env_path)

        self.assertEqual(values["A2AT_LLM_API_KEY"], "sk-interpolated")

    def test_config_load_merges_file_values_over_environment(self) -> None:
        from a2a_t.config.models import DEFAULT_LLM_MAX_ATTEMPTS, A2ATConfig

        temp_root = self.make_temp_dir("prompt_env_precedence")
        env_path = temp_root / ".env"
        env_path.write_text(
            "\n".join(
                [
                    "A2AT_LANGUAGE=zh-CN",
                    "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR=./prompts",
                    "A2AT_LLM_MAX_ATTEMPTS=",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        environment = {
            "A2AT_LANGUAGE": "en-US",
            "A2AT_INPUT_TEXT_MAX_CHARS": "321",
            "A2AT_PROMPT_SOURCE_TYPE": "local_file",
            "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR": "/environment/prompts",
            "A2AT_LLM_MAX_ATTEMPTS": "8",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            config = A2ATConfig.load(env_path)

        self.assertEqual(config.prompt.language, "zh-CN")
        self.assertEqual(config.prompt.source_type, "local_file")
        self.assertEqual(config.prompt.local_root_dir, str((temp_root / "prompts").resolve()))
        self.assertEqual(config.input_limits.max_text_chars, 321)
        self.assertEqual(config.llm.max_attempts, DEFAULT_LLM_MAX_ATTEMPTS)

    def test_config_load_uses_environment_when_default_file_is_missing(self) -> None:
        from a2a_t.config.models import A2ATConfig

        missing_path = self.make_temp_dir("prompt_env_default_missing") / ".env"
        environment = {
            "A2AT_LANGUAGE": "zh-CN",
            "A2AT_INPUT_TEXT_MAX_CHARS": "456",
            "A2AT_PROMPT_SOURCE_TYPE": "local_file",
            "A2AT_PROMPT_RESOURCE_LOCAL_ROOT_DIR": "relative-prompts",
            "A2AT_LLM_MAX_ATTEMPTS": "7",
        }

        with mock.patch.dict(os.environ, environment, clear=True):
            config = A2ATConfig.load(default_path=missing_path)

        self.assertEqual(config.prompt.language, "zh-CN")
        self.assertEqual(config.prompt.source_type, "local_file")
        self.assertEqual(config.prompt.local_root_dir, str((Path.cwd() / "relative-prompts").resolve()))
        self.assertEqual(config.input_limits.max_text_chars, 456)
        self.assertEqual(config.llm.max_attempts, 7)

    def test_config_load_still_rejects_an_explicit_missing_file(self) -> None:
        from a2a_t.config.models import A2ATConfig

        missing_path = self.make_temp_dir("prompt_env_explicit_missing") / ".env"
        with mock.patch.dict(os.environ, {"A2AT_LANGUAGE": "zh-CN"}, clear=True):
            with self.assertRaises(ConfigFileNotFoundError):
                A2ATConfig.load(missing_path)

    def test_prompt_runtime_default_root_is_the_packaged_resource_tree(self) -> None:
        import a2a_t
        import a2a_t.config.models as config_models

        packaged_root = Path(a2a_t.__file__).resolve().parent / "prompt_resources"

        self.assertEqual(config_models._default_prompt_resource_root_dir(), str(packaged_root))


if __name__ == "__main__":
    unittest.main()
