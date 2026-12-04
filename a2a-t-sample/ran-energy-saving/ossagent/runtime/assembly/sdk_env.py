"""Temporary SDK environment preparation for one client run."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Final

from dotenv import dotenv_values
from shared.config import (
    SampleConfig,
    merge_sample_process_env,
)
from shared.sdk_env import SdkEnvFile, prepare_sdk_env

#: Prefix of the temporary SDK ``.env`` directories.
_SDK_ENV_PREFIX: Final[str] = "a2at-ran-client-env-"

_LOGGER = logging.getLogger("ran_energy_saving.client_runtime")

def _env_values(env_path: Path | None) -> dict[str, str]:
    """Read the source ``.env`` values with the shell overlay (empty when the file is missing)."""
    if env_path is None or not env_path.exists():
        values: dict[str, str] = {}
    else:
        values = {
            str(key): str(value)
            for key, value in dotenv_values(env_path).items()
            if key is not None and value is not None
        }
    return merge_sample_process_env(values)


def prepare_client_sdk_env(
    config: SampleConfig,
    env_path: Path | None = None,
) -> SdkEnvFile:
    """Build a per-run SDK ``.env`` without mutating the caller's file.

    The builder lives in :mod:`shared.sdk_env` so the server runtime can use it without importing
    this module; this wrapper keeps the historical client entry point and its directory prefix.

    Args:
        config: resolved sample configuration.
        env_path: source ``.env``; defaults to ``$CWD/.env``.

    Returns:
        The generated file and the temporary directory owning it.
    """
    return prepare_sdk_env(config, env_path, prefix=_SDK_ENV_PREFIX)


