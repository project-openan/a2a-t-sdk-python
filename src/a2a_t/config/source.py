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
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

from a2a_t.config.errors import ConfigFileNotFoundError


def default_env_path() -> Path:
    """Return the default ``.env`` path used by SDK configuration loaders.

    The path is ``package_data/.env`` at the root of a source checkout, resolved from this module's
    location rather than the working directory. An installed package does not ship that file, so
    after ``pip install`` the path normally does not exist and the loaders fall back to OS
    environment variables.
    """
    return Path(__file__).resolve().parents[3] / "package_data" / ".env"


class DotEnvConfigSource:
    """Read configuration only from a .env file."""

    @staticmethod
    def load(path: Path) -> dict[str, str]:
        """Load key/value pairs from the given .env file, including explicit empty values."""
        if not path.exists():
            raise ConfigFileNotFoundError(path)

        file_values = dotenv_values(path)
        return {key: value for key, value in file_values.items() if key is not None and value is not None}


@dataclass(frozen=True, slots=True)
class ResolvedConfigValues:
    """Merged configuration values and the base directory for relative resource paths."""

    values: dict[str, str]
    base_dir: Path | None


def load_config_values(env_path: Path | None = None, *, default_path: Path | None = None) -> ResolvedConfigValues:
    """Resolve SDK configuration from a .env file with OS environment fallback.

    Keys defined by the file take precedence over same-named OS environment variables, including
    explicitly empty file values. A missing file is tolerated only when ``env_path`` is omitted;
    an explicitly supplied missing path still raises :class:`ConfigFileNotFoundError`.

    Args:
        env_path: explicitly supplied configuration file, or ``None`` to use the default path.
        default_path: optional default path override used when ``env_path`` is ``None``.

    Returns:
        the merged values and the loaded file's parent directory, or ``None`` when no file loaded.
    """
    resolved_path = env_path if env_path is not None else default_path or default_env_path()
    try:
        file_values = DotEnvConfigSource.load(resolved_path)
    except ConfigFileNotFoundError:
        if env_path is not None:
            raise
        file_values = {}
        base_dir = None
    else:
        base_dir = resolved_path.parent

    values = dict(os.environ)
    values.update(file_values)
    return ResolvedConfigValues(values=values, base_dir=base_dir)
