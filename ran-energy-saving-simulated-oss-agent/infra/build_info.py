"""Build provenance of the running instance.

The restricted zone needs the exact code revision that produced a run. The sample does not embed a
version at install time, so this module asks the checkout it runs from. A deployment without
``.git`` (a copied tree, a container image) reports ``unknown`` instead of inventing a revision.
"""

from __future__ import annotations

import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Final

#: The sample root; this module lives at ``<root>/infra/build_info.py``.
PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[1]

#: ``git`` must answer inside a forensic request; a hung repository is not evidence.
_GIT_TIMEOUT_SECONDS: Final[float] = 2.0


def read_git_commit(root: Path = PROJECT_ROOT) -> str:
    """Return ``<short-sha>[-dirty]`` of ``root``, or ``unknown``.

    ``-dirty`` marks a tracked working-tree modification, because the restricted zone must know
    whether the binary matches the commit. Untracked local notes (``docs-local/``, ``runs/``) do
    not mark the build dirty; only tracked code does.

    Args:
        root: repository root to inspect.

    Returns:
        The short commit with an optional ``-dirty`` suffix, or ``unknown`` when this is not a
        readable git work tree or git is unavailable.
    """
    try:
        revision = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = revision.stdout.strip()
    if revision.returncode != 0 or not sha:
        return "unknown"
    try:
        dirty = subprocess.run(
            ["git", "-C", str(root), "diff-index", "--quiet", "HEAD", "--"],
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return sha
    return f"{sha}-dirty" if dirty.returncode == 1 else sha


@lru_cache(maxsize=1)
def git_commit() -> str:
    """Return the running instance's commit, resolved once per process."""
    return read_git_commit()


def sdk_version() -> str:
    """Return the installed A2A-T SDK version, or ``unknown`` when it is not importable."""
    try:
        from a2a_t import __version__
    except (ImportError, AttributeError):
        return "unknown"
    return str(__version__)


__all__ = ["PROJECT_ROOT", "git_commit", "read_git_commit", "sdk_version"]
