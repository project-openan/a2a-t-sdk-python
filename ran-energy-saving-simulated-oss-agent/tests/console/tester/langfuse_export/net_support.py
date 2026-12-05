"""Shared helpers for the remaining network/config tests (not collected by pytest)."""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path

from fix_support import FakeResponse  # re-exported for the net tests

TMP_ROOT = Path("tmp_test_net")
PROXY_USER = "proxyuser"
PROXY_PASS = "Sup3rSecret"
PROXY_SECRET = f"{PROXY_USER}:{PROXY_PASS}"


@contextmanager
def workdir(name: str):
    """Create ``tmp_test_net/<name>`` and always remove it afterwards."""
    path = TMP_ROOT / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
        try:
            TMP_ROOT.rmdir()
        except OSError:
            pass


__all__ = ["FakeResponse", "PROXY_SECRET", "workdir"]
