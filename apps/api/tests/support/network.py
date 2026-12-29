"""Register disposable loopback HTTP ports used by integration tests."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Lock

_registered_ports: set[int] = set()
_lock = Lock()


def register_loopback_port(port: int) -> None:
    """Allow a test-owned loopback TCP port for the current process."""
    if not 1 <= port <= 65535:
        raise ValueError(f"Invalid loopback port: {port}")
    with _lock:
        _registered_ports.add(port)


def unregister_loopback_port(port: int) -> None:
    """Remove a test-owned loopback TCP port from the current process."""
    with _lock:
        _registered_ports.discard(port)


@contextmanager
def registered_loopback_port(port: int):
    """Temporarily allow a test-owned loopback TCP port."""
    register_loopback_port(port)
    try:
        yield
    finally:
        unregister_loopback_port(port)


def registered_loopback_ports() -> set[int]:
    """Return a snapshot of currently registered test-owned ports."""
    with _lock:
        return set(_registered_ports)
