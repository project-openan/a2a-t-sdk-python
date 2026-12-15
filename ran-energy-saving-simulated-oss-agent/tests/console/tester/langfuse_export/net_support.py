"""Shared helpers for the remaining network/config tests (not collected by pytest)."""

from __future__ import annotations

import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from fix_support import FakeResponse  # re-exported for the net tests

PROXY_USER = "proxyuser"
PROXY_PASS = "Sup3rSecret"
PROXY_SECRET = f"{PROXY_USER}:{PROXY_PASS}"


@contextmanager
def workdir(name: str):
    """Create ``<unique-root>/<name>`` and remove the root afterwards.

    ``tmp_path`` is unusable here (the sandbox denies ``%TEMP%``), and pytest-xdist runs files
    on several workers, so a fixed path would let one worker delete another's directory. The
    requested name stays the leaf so tests may still write to ``cwd.parent`` safely.
    """
    root = Path(tempfile.mkdtemp(prefix="tmp_test_net_", dir="."))
    path = root / name
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(root, ignore_errors=True)


__all__ = ["FakeResponse", "PROXY_SECRET", "workdir"]
