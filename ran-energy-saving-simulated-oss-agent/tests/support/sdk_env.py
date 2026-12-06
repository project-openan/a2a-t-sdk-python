"""Test-only helpers that point the A2A-T SDK at a temporary configuration file."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from infra.config import SampleConfig
from infra.sdk_env import prepare_sdk_env

#: Prefix of the temporary SDK ``.env`` directories these tests create and own.
TEST_ENV_PREFIX: Final[str] = "a2at-ran-energy-saving-test-env-"


def prepare_sdk_env_path(config: SampleConfig, env_path: Path | None = None) -> Path:
    """Return the ``.env`` file the A2A-T SDK should read for one test.

    The caller-provided file (defaults to ``$CWD/.env``) is never modified: both modes write a
    temporary copy. In live mode the copy keeps the SDK endpoint values of the source file and
    normalizes empty or missing ``A2AT_LLM_*`` keys from :class:`SampleConfig`.

    Args:
        config: resolved sample configuration.
        env_path: optional source ``.env`` path.

    Raises:
        FileNotFoundError: when the resolved file does not exist.
    """
    base_path = env_path or Path.cwd() / ".env"
    if not base_path.exists():
        raise FileNotFoundError(f"Live mode requires an SDK .env file at {base_path}")
    return prepare_sdk_env(config, base_path, prefix=TEST_ENV_PREFIX).path
