"""Helpers for tests that need a real ASGI server on a real socket."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import uvicorn

#: Budgets of an in-process ASGI server: bind/publication and graceful shutdown.
SERVER_START_TIMEOUT_SECONDS: float = 10.0
SERVER_STOP_TIMEOUT_SECONDS: float = 5.0


def free_tcp_port(host: str = "127.0.0.1") -> int:
    """Return an OS-assigned TCP port that is free at the time of the call."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@contextmanager
def running_http_app(app: Any, *, host: str = "127.0.0.1") -> Generator[str, None, None]:
    """Serve one ASGI app on an ephemeral port and yield its base URL.

    ``httpx.ASGITransport`` buffers a response body before the caller sees it, which hides whether
    an SSE stream forwards frames produced after the caller consumed ``finished``. A real uvicorn
    server keeps the stream interactive (the Run Explorer's live behavior).
    """
    port = free_tcp_port(host)
    uvicorn_server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=uvicorn_server.run, name=f"ran-test-ui-{port}", daemon=True)
    thread.start()
    deadline = time.monotonic() + SERVER_START_TIMEOUT_SECONDS
    try:
        while not uvicorn_server.started:
            if not thread.is_alive():
                raise RuntimeError("The in-process Web UI exited before listening")
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"The in-process Web UI did not start within {SERVER_START_TIMEOUT_SECONDS:g}s"
                )
            time.sleep(0.01)
        yield f"http://{host}:{port}"
    finally:
        uvicorn_server.should_exit = True
        thread.join(timeout=SERVER_STOP_TIMEOUT_SECONDS)
